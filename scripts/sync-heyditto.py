#!/usr/bin/env python3
"""Open or merge the tap update PR for the latest verified @heyditto/cli release."""

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

TAP = "ditto-assistant/homebrew-tap"
BOT = "github-actions[bot]"
DITTO = "ditto-code[bot]"
FORMULA = "Formula/heyditto.rb"
LATEST_URL = "https://registry.npmjs.org/@heyditto%2fcli/latest"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
POLL_SECONDS = 20
WAIT_SECONDS = 15 * 60


def _load_updater():
    spec = importlib.util.spec_from_file_location(
        "update_formula", Path(__file__).with_name("update-formula.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = _load_updater()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*command, data=None):
    return subprocess.run(command, input=data, text=True, check=True, stdout=subprocess.PIPE).stdout


def api(path, *, method="GET", data=None, paginated=False):
    args = ["gh", "api", "--method", method, path]
    if paginated:
        args += ["--paginate", "--slurp"]
    if data is not None:
        args += ["--input", "-"]
    result = run(*args, data=None if data is None else json.dumps(data))
    return json.loads(result) if result.strip() else None


def version_key(value):
    return tuple(map(int, value.split(".")))


def current_formula_version(text):
    matches = re.findall(
        rf'^  url "https://registry\.npmjs\.org/@heyditto/cli/-/cli-({VERSION})\.tgz"$',
        text,
        re.M,
    )
    require(len(matches) == 1, f"Cannot determine the installed version in {FORMULA}")
    return matches[0]


def latest_npm_release():
    meta = json.loads(updater.fetch(LATEST_URL))
    version = meta.get("version")
    integrity = (meta.get("dist") or {}).get("integrity")
    require(
        meta.get("name") == updater.PACKAGE_NAME
        and isinstance(version, str)
        and re.fullmatch(VERSION, version)
        and isinstance(integrity, str)
        and integrity.startswith("sha512-"),
        "Unexpected @heyditto/cli latest npm metadata",
    )
    return version, integrity


def plan_update(current_text, version):
    before = version_key(current_formula_version(current_text))
    after = version_key(version)
    if before > after:
        return None, None
    next_text, info = updater.prepare_formula_content(version, current_text)
    if before == after:
        require(next_text == current_text, f"Assets changed for the existing version in {FORMULA}")
        return None, info
    if next_text == current_text:
        return None, info
    return next_text, info


def verify_head(base, head, expected_text):
    comparison = api(f"repos/{TAP}/compare/{base}...{head}")
    files = comparison["files"]
    require(
        {item["filename"] for item in files} == {FORMULA}
        and all(item["status"] == "modified" for item in files),
        "The release branch contains unexpected files",
    )
    response = api(f"repos/{TAP}/contents/{FORMULA}?ref={head}")
    require(response["encoding"] == "base64", f"Cannot read {FORMULA} from the release branch")
    require(
        base64.b64decode(response["content"]).decode() == expected_text,
        f"Unexpected contents in release branch at {FORMULA}",
    )


def has_approval(number, head):
    reviews = api(f"repos/{TAP}/pulls/{number}/reviews?per_page=100", paginated=True)
    verdicts = [
        review for page in reviews for review in page
        if (review["user"] or {}).get("login") == DITTO
        and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
    ]
    if not verdicts:
        return False
    review = verdicts[-1]
    verdict = f"<!-- ditto-review-verdict:v1:APPROVE:{head} -->"
    return (
        review["state"] == "APPROVED"
        and review["commit_id"] == head
        and verdict in (review["body"] or "")
    )


def reviewed_merge_state(number, head):
    if not has_approval(number, head):
        return None
    runs = api(f"repos/{TAP}/commits/{head}/check-runs?filter=latest&per_page=100", paginated=True)
    checks = [check for page in runs for check in page["check_runs"]]
    passing = {"success", "neutral", "skipped"}
    if not all(check["status"] == "completed" and check["conclusion"] in passing for check in checks):
        return None
    if not any(
        check["name"] == "Ditto Review"
        and (check["app"] or {}).get("slug") == "ditto-code"
        and check["conclusion"] == "success"
        for check in checks
    ):
        return None
    pages = api(f"repos/{TAP}/commits/{head}/status?per_page=100", paginated=True)
    if any(status["state"] != "success" for page in pages for status in page["statuses"]):
        return None
    decision = json.loads(
        run("gh", "pr", "view", str(number), "--repo", TAP, "--json", "reviewDecision,mergeStateStatus,mergeable")
    )
    if decision["reviewDecision"] != "APPROVED" or decision["mergeable"] != "MERGEABLE":
        return None
    query = """
      query($number: Int!, $endCursor: String) {
        repository(owner: "ditto-assistant", name: "homebrew-tap") {
          pullRequest(number: $number) {
            reviewThreads(first: 100, after: $endCursor) {
              nodes { isResolved }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }
    """
    threads = json.loads(
        run("gh", "api", "graphql", "--paginate", "--slurp", "-f", f"query={query}", "-F", f"number={number}")
    )
    if all(
        thread["isResolved"]
        for page in threads
        for thread in page["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    ):
        return decision["mergeStateStatus"]
    return None


def open_update(branch, version, base, expected_text, info):
    ref = f"refs/heads/{branch}"
    existing = run("git", "ls-remote", "origin", ref).split()
    if existing:
        # A runner can stop after pushing but before creating the PR.
        verify_head(base, existing[0], expected_text)
    else:
        Path(FORMULA).write_text(expected_text)
        run("git", "add", "--", FORMULA)
        run(
            "git",
            "-c", f"user.name={BOT}",
            "-c", f"user.email=41898282+{BOT}@users.noreply.github.com",
            "commit", "-m", f"feat: update heyditto to {version}",
        )
        run(
            "git",
            "-c", "credential.helper=",
            "-c", "credential.helper=!gh auth git-credential",
            "push", "origin", f"HEAD:{ref}",
        )
    return api(
        f"repos/{TAP}/pulls",
        method="POST",
        data={
            "base": "main",
            "head": branch,
            "title": f"feat: update heyditto to {version}",
            "body": (
                f"Updates `Formula/heyditto.rb` to published `@heyditto/cli` `v{version}` "
                f"(source commit `{info['commit']}`).\n\n"
                "Verified npm tarball SHA-512 integrity, SLSA provenance / release tag commit match, "
                "source `package-lock.json` parity, `dist/update-lock.json` integrity match, and Node 24 support. "
                "This PR will merge after macOS/Linux formula validation passes and Ditto approves its current commit."
            ),
        },
    )


def find_release_prs(version):
    prefix = f"release/heyditto-v{version}-"
    pulls = api(f"repos/{TAP}/pulls?state=all&base=main&per_page=100", paginated=True)
    return [
        pr for page in pulls for pr in page
        if (pr["head"]["repo"] or {}).get("full_name") == TAP
        and re.fullmatch(re.escape(prefix) + r"[0-9a-f]{16}", pr["head"]["ref"])
    ]


def write_outputs(outputs):
    github_output = os.environ.get("GITHUB_OUTPUT")
    if not github_output:
        return
    with open(github_output, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def ensure_pr(dry_run):
    version, _integrity = latest_npm_release()
    current_text = Path(FORMULA).read_text()
    expected_text, info = plan_update(current_text, version)
    if expected_text is None:
        print(f"Homebrew is already current with @heyditto/cli v{version}.")
        write_outputs({"needs_merge": "false"})
        return None
    if dry_run:
        print(f"Would update {FORMULA} to @heyditto/cli v{version} (source {info['commit']}).")
        write_outputs({"needs_merge": "false"})
        return None

    base = run("git", "rev-parse", "HEAD").strip()
    fingerprint = hashlib.sha256(expected_text.encode()).hexdigest()[:16]
    branch = f"release/heyditto-v{version}-{fingerprint}"
    matches = find_release_prs(version)
    if not matches:
        pr = open_update(branch, version, base, expected_text, info)
        print(f"Opened {pr['html_url']} at {pr['head']['sha']}.")
    else:
        require(len(matches) == 1, "Multiple pull requests found for this version")
        pr = matches[0]
        if pr["state"] != "open":
            print(f"{pr['html_url']} is closed. Leaving that decision in place.")
            write_outputs({"needs_merge": "false"})
            return None
        require(
            (pr["user"] or {}).get("login") == BOT and pr["base"]["ref"] == "main",
            "Only automation's same-repository release PR may be merged",
        )
        verify_head(base, pr["head"]["sha"], expected_text)
        print(f"Found open release PR {pr['html_url']} at {pr['head']['sha']}.")

    write_outputs({
        "needs_merge": "true",
        "pr_number": str(pr["number"]),
        "head_sha": pr["head"]["sha"],
        "version": version,
    })
    return pr


def reconcile_merge(expected_head):
    """Attempt one merge check. Return True while waiting for Ditto approval."""
    version, integrity = latest_npm_release()
    current_text = Path(FORMULA).read_text()
    expected_text, _info = plan_update(current_text, version)
    if expected_text is None:
        print(f"Homebrew is already current with @heyditto/cli v{version}.")
        return False

    base = run("git", "rev-parse", "HEAD").strip()
    matches = find_release_prs(version)
    require(len(matches) == 1, "Expected one pull request for this version")
    pr = matches[0]
    if pr["state"] != "open":
        print(f"{pr['html_url']} is closed. Leaving that decision in place.")
        return False
    require(
        (pr["user"] or {}).get("login") == BOT and pr["base"]["ref"] == "main",
        "Only automation's same-repository release PR may be merged",
    )
    head = pr["head"]["sha"]
    if expected_head and head != expected_head:
        print(f"{pr['html_url']} head changed from validated {expected_head} to {head}; waiting for next run.")
        return False
    verify_head(base, head, expected_text)
    number = pr["number"]
    merge_state = None if pr["draft"] else reviewed_merge_state(number, head)
    if merge_state not in {"BEHIND", "CLEAN"}:
        print(f"Waiting for current-head Ditto approval and green checks on {pr['html_url']}.")
        return True
    if latest_npm_release() != (version, integrity):
        print("The latest @heyditto/cli npm release changed during verification. Leaving this PR open.")
        return False
    if api(f"repos/{TAP}/git/ref/heads/main")["object"]["sha"] != base:
        print("Tap main changed during verification. Rechecking the PR.")
        return True
    if merge_state == "BEHIND":
        api(f"repos/{TAP}/pulls/{number}/update-branch", method="PUT", data={"expected_head_sha": head})
        print(f"Updated {pr['html_url']} from main; next run will revalidate and merge its new head.")
        return False
    merged = api(
        f"repos/{TAP}/pulls/{number}/merge",
        method="PUT",
        data={"sha": head, "merge_method": "squash"},
    )
    require(merged["merged"], "GitHub did not merge the approved release PR")
    print(f"Merged {pr['html_url']} at {merged['sha']}.")
    return False


def wait_and_merge(expected_head):
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        if not reconcile_merge(expected_head):
            return
        if time.monotonic() >= deadline:
            sys.exit(
                "Timed out waiting for exact-head Ditto approval and green checks; "
                "the release PR remains open and was not merged."
            )
        time.sleep(POLL_SECONDS)
        run("git", "fetch", "--quiet", "origin", "main")
        run("git", "reset", "--quiet", "--hard", "FETCH_HEAD")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "merge"])
    parser.add_argument("--expected-head", default="")
    args = parser.parse_args()
    dry_run = os.environ.get("DRY_RUN", "true") != "false"
    if args.action == "plan":
        ensure_pr(dry_run)
    elif args.action == "merge":
        if dry_run:
            print("Dry run: skipping merge.")
            return
        wait_and_merge(args.expected_head)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"HeyDitto tap sync failed: {error}")
