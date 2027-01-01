#!/usr/bin/env python3
"""Prepare a reviewed formula update only after npm has published the artifact."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import urllib.request

PACKAGE_NAME = "@heyditto/cli"
SOURCE_REPO = "ditto-assistant/ditto-cli"
SOURCE_REPO_URL = f"https://github.com/{SOURCE_REPO}"
PUBLISH_WORKFLOW_PATH = ".github/workflows/publish.yml"
SIGNER_WORKFLOW = f"{SOURCE_REPO}/{PUBLISH_WORKFLOW_PATH}"
SIGNER_SAN = f"{SOURCE_REPO_URL}/{PUBLISH_WORKFLOW_PATH}@refs/heads/main"
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
ATTESTATIONS_PREFIX = "https://registry.npmjs.org/-/npm/v1/attestations/"
SLSA_PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
STABLE_VERSION_RE = r"[0-9]+\.[0-9]+\.[0-9]+"


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def require(condition, message):
    if not condition:
        raise ValueError(f"update-formula: {message}")


def release_commit(version):
    tag = f"refs/tags/v{version}"
    result = subprocess.run(
        ["git", "ls-remote", "--tags", f"{SOURCE_REPO_URL}.git", tag, tag + "^{}"],
        check=True, capture_output=True, text=True, timeout=60,
    )
    refs = dict(line.split()[::-1] for line in result.stdout.splitlines())
    commit = refs.get(tag + "^{}", refs.get(tag))
    require(commit and re.fullmatch(r"[0-9a-f]{40}", commit), "published release tag is missing or invalid")
    return commit


def verify_sigstore_bundle(archive_bytes, bundle):
    """Cryptographically verify the Sigstore bundle against the tarball and GitHub Actions OIDC identity."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        tarball_path = tmp / "package.tgz"
        bundle_path = tmp / "bundle.json"
        tarball_path.write_bytes(archive_bytes)
        bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
        try:
            result = subprocess.run(
                [
                    "gh", "attestation", "verify", str(tarball_path),
                    "--bundle", str(bundle_path),
                    "--digest-alg", "sha512",
                    "--repo", SOURCE_REPO,
                    "--signer-workflow", SIGNER_WORKFLOW,
                    "--source-ref", "refs/heads/main",
                    "--cert-oidc-issuer", OIDC_ISSUER,
                    "--predicate-type", SLSA_PREDICATE_TYPE,
                    "--format", "json",
                ],
                capture_output=True, text=True, timeout=60,
            )
        except OSError as error:
            raise ValueError(f"update-formula: Sigstore verifier unavailable: {error}") from error
    require(
        result.returncode == 0,
        f"Sigstore provenance verification failed: {(result.stderr or result.stdout).strip()}",
    )
    try:
        entries = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("update-formula: Sigstore verifier returned invalid JSON") from error
    require(isinstance(entries, list) and len(entries) == 1, "expected one verified Sigstore provenance result")
    verification = entries[0].get("verificationResult")
    require(isinstance(verification, dict), "missing Sigstore verificationResult")
    return verification


def verify_provenance_commit(meta, version, archive_bytes, expected_sha512_hex):
    attestations_meta = (meta.get("dist") or {}).get("attestations") or {}
    attestations_url = attestations_meta.get("url")
    if not attestations_url:
        return None
    require(
        isinstance(attestations_url, str) and attestations_url.startswith(ATTESTATIONS_PREFIX),
        "unexpected npm attestation URL",
    )
    payload_doc = json.loads(fetch(attestations_url))
    slsa_items = [
        item for item in payload_doc.get("attestations", [])
        if item.get("predicateType") == SLSA_PREDICATE_TYPE
    ]
    require(len(slsa_items) == 1, "expected one SLSA provenance attestation")
    bundle = slsa_items[0].get("bundle")
    require(isinstance(bundle, dict), "SLSA provenance attestation is missing its Sigstore bundle")

    verification = verify_sigstore_bundle(archive_bytes, bundle)
    cert = (verification.get("signature") or {}).get("certificate") or {}
    require(
        cert.get("issuer") == OIDC_ISSUER
        and cert.get("subjectAlternativeName") == SIGNER_SAN
        and cert.get("sourceRepositoryURI") == SOURCE_REPO_URL
        and cert.get("sourceRepositoryRef") == "refs/heads/main",
        "verified Sigstore certificate identity mismatch",
    )
    cert_commit = cert.get("sourceRepositoryDigest")
    signer_commit = cert.get("buildSignerDigest")
    require(
        isinstance(cert_commit, str)
        and re.fullmatch(r"[0-9a-f]{40}", cert_commit)
        and cert_commit == signer_commit,
        "verified Sigstore certificate is missing a consistent source commit digest",
    )

    statement = verification.get("statement") or {}
    subjects = statement.get("subject") or []
    expected_subject = f"pkg:npm/%40heyditto/cli@{version}"
    require(
        any(
            sub.get("name") == expected_subject
            and (sub.get("digest") or {}).get("sha512") == expected_sha512_hex
            for sub in subjects
        ),
        "SLSA provenance subject does not match published tarball",
    )
    build_def = (statement.get("predicate") or {}).get("buildDefinition") or {}
    workflow = (build_def.get("externalParameters") or {}).get("workflow") or {}
    require(
        workflow.get("repository") == SOURCE_REPO_URL
        and workflow.get("path") == PUBLISH_WORKFLOW_PATH
        and workflow.get("ref") == "refs/heads/main",
        "SLSA provenance workflow identity mismatch",
    )
    expected_uri = f"git+{SOURCE_REPO_URL}@refs/heads/main"
    commits = [
        (dep.get("digest") or {}).get("gitCommit")
        for dep in build_def.get("resolvedDependencies") or []
        if dep.get("uri") == expected_uri
    ]
    commits = [c for c in commits if isinstance(c, str) and re.fullmatch(r"[0-9a-f]{40}", c)]
    require(len(commits) == 1 and commits[0] == cert_commit, "SLSA provenance commit does not match verified signer digest")
    return cert_commit


def resolve_source_commit(meta, version, archive_bytes, expected_sha512_hex):
    git_head = meta.get("gitHead")
    provenance_commit = verify_provenance_commit(meta, version, archive_bytes, expected_sha512_hex)
    if git_head is not None:
        require(isinstance(git_head, str) and re.fullmatch(r"[0-9a-f]{40}", git_head), "npm must identify its source commit")
        if provenance_commit is not None:
            require(git_head == provenance_commit, "npm gitHead does not match SLSA provenance commit")
        commit = git_head
    else:
        require(provenance_commit is not None, "npm must identify its source commit via gitHead or SLSA provenance")
        commit = provenance_commit
    require(release_commit(version) == commit, "npm source commit does not match the published release tag")
    return commit


def verify_update_lock(tar, version, lock_packages):
    member = tar.extractfile("package/dist/update-lock.json")
    require(member is not None, "published tarball is missing dist/update-lock.json")
    update_lock = json.load(member)
    require(
        update_lock.get("name") == PACKAGE_NAME
        and update_lock.get("packageVersion") == version
        and isinstance(update_lock.get("packages"), list),
        "published update-lock metadata mismatch",
    )
    for item in update_lock["packages"]:
        pkg_path = item.get("path")
        locked = lock_packages.get(pkg_path)
        require(
            locked is not None
            and locked.get("version") == item.get("version")
            and locked.get("resolved") == item.get("resolved")
            and locked.get("integrity") == item.get("integrity"),
            f"published update-lock does not match source package-lock.json: {pkg_path}",
        )


def prepare_formula_content(version, formula_text):
    require(re.fullmatch(STABLE_VERSION_RE, version), "use an exact stable version")
    meta = json.loads(fetch(f"https://registry.npmjs.org/@heyditto%2fcli/{version}"))
    require(meta.get("name") == PACKAGE_NAME and meta.get("version") == version, "published release metadata or formula structure mismatch")
    url = f"https://registry.npmjs.org/@heyditto/cli/-/cli-{version}.tgz"
    require((meta.get("dist") or {}).get("tarball") == url, "published release metadata or formula structure mismatch")
    archive = fetch(url)
    digest_bytes = hashlib.sha512(archive).digest()
    expected_sri = "sha512-" + base64.b64encode(digest_bytes).decode()
    require((meta.get("dist") or {}).get("integrity") == expected_sri, "npm tarball integrity mismatch")
    commit = resolve_source_commit(meta, version, archive, digest_bytes.hex())
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        package = json.load(tar.extractfile("package/package.json"))
        require(package.get("name") == meta["name"] and package.get("version") == version, "published release metadata or formula structure mismatch")
        require((package.get("bin") or {}).get("heyditto") == "dist/entry.js", "review launcher changes manually")
        require(package.get("license") == "MIT", "review license changes manually")
        minimum = re.search(r"(?:^| \|\| )\^24\.(\d+\.\d+)(?:$| \|\| )", (package.get("engines") or {}).get("node", ""))
        require(minimum, "review changed Node support manually")
        node_version = "24." + minimum[1]
        lock_url = f"https://raw.githubusercontent.com/{SOURCE_REPO}/{commit}/package-lock.json"
        lock_bytes = fetch(lock_url)
        lock = json.loads(lock_bytes)
        lock_packages = lock.get("packages") or {}
        root = lock_packages.get("") or {}
        require(root.get("name") == package["name"], "published release metadata or formula structure mismatch")
        for key in ("dependencies", "optionalDependencies", "engines", "bin"):
            require(root.get(key) == package.get(key), f"published package/source lock mismatch: {key}")
        verify_update_lock(tar, version, lock_packages)

    content = formula_text
    content, count = re.subn(r"https://registry.npmjs.org/@heyditto/cli/-/cli-[0-9.]+\.tgz", url, content)
    require(count == 1, "published release metadata or formula structure mismatch")
    checksums = iter((hashlib.sha256(archive).hexdigest(), hashlib.sha256(lock_bytes).hexdigest()))
    content, count = re.subn(r'sha256 "[0-9a-f]{64}"', lambda _: f'sha256 "{next(checksums)}"', content)
    require(count == 2, "published release metadata or formula structure mismatch")
    content, count = re.subn(r"https://raw.githubusercontent.com/ditto-assistant/ditto-cli/[0-9a-f]{40}/package-lock.json", lock_url, content)
    require(count == 1, "published release metadata or formula structure mismatch")
    content, count = re.subn(r"24\.\d+\.\d+", node_version, content)
    require(count == 2, "published release metadata or formula structure mismatch")
    return content, {
        "version": version,
        "commit": commit,
        "node_version": node_version,
        "tarball_url": url,
        "tarball_integrity": expected_sri,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="an exact published stable npm version")
    args = parser.parse_args()
    if not re.fullmatch(STABLE_VERSION_RE, args.version):
        parser.error("use an exact stable version")
    formula = Path(__file__).resolve().parents[1] / "Formula/heyditto.rb"
    content, info = prepare_formula_content(args.version, formula.read_text())
    formula.write_text(content)
    print(f"Prepared {info['version']}; source {info['commit']}; Node >= {info['node_version']} <25")
    print("Review the diff, install/test it, then publish a PR. No release or push performed.")


if __name__ == "__main__":
    main()
