import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sync_heyditto", ROOT / "scripts/sync-heyditto.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

HEAD = "a" * 40
BASE = "b" * 40
CURRENT = (
    '  url "https://registry.npmjs.org/@heyditto/cli/-/cli-3.88.0.tgz"\n'
    f'  sha256 "{"1" * 64}"\n'
)
UPDATED = (
    '  url "https://registry.npmjs.org/@heyditto/cli/-/cli-3.89.0.tgz"\n'
    f'  sha256 "{"2" * 64}"\n'
)
INFO = {"version": "3.89.0", "commit": "c" * 40, "node_version": "24.22.1"}
PR = {
    "number": 5,
    "html_url": "https://github.com/ditto-assistant/homebrew-tap/pull/5",
    "state": "open",
    "draft": False,
    "user": {"login": sync.BOT},
    "head": {"sha": HEAD, "ref": "release/heyditto-v3.89.0-" + "3" * 16, "repo": {"full_name": sync.TAP}},
    "base": {"ref": "main"},
}


class SyncHeydittoTests(unittest.TestCase):
    def test_plan_update_never_downgrades_and_detects_changed_existing_assets(self):
        with patch.object(sync.updater, "prepare_formula_content", return_value=(UPDATED, INFO)):
            text, info = sync.plan_update(CURRENT, "3.89.0")
            self.assertEqual(text, UPDATED)
            self.assertEqual(info, INFO)

        text, info = sync.plan_update(CURRENT, "3.87.0")
        self.assertIsNone(text)
        self.assertIsNone(info)

        with patch.object(sync.updater, "prepare_formula_content", return_value=(CURRENT, INFO)):
            text, _ = sync.plan_update(CURRENT, "3.88.0")
            self.assertIsNone(text)

        with patch.object(sync.updater, "prepare_formula_content", return_value=(UPDATED, INFO)):
            with self.assertRaisesRegex(ValueError, "Assets changed for the existing version"):
                sync.plan_update(CURRENT, "3.88.0")

    def test_only_current_ditto_verdict_counts(self):
        review = {
            "state": "APPROVED",
            "user": {"login": sync.DITTO},
            "commit_id": HEAD,
            "body": f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
        }
        cases = [
            ([review], True),
            ([{**review, "commit_id": BASE}], False),
            ([{**review, "user": {"login": "another-login"}}], False),
            ([{**review, "user": None}], False),
            ([{**review, "body": "Looks good"}], False),
            ([{**review, "body": None}], False),
            ([review, {**review, "state": "CHANGES_REQUESTED"}], False),
            ([{**review, "state": "DISMISSED"}], False),
        ]
        for reviews, expected in cases:
            with self.subTest(reviews=reviews), patch.object(sync, "api", return_value=[reviews]):
                self.assertEqual(expected, sync.has_approval(5, HEAD))

    def test_reconcile_merge_only_merges_exact_validated_approved_head(self):
        for merge_state, expected_head, newer, write in [
            (None, HEAD, False, None),
            ("CLEAN", "d" * 40, False, None),
            ("CLEAN", HEAD, True, None),
            ("CLEAN", HEAD, False, ("merge", {"sha": HEAD, "merge_method": "squash"})),
            ("BEHIND", HEAD, False, ("update-branch", {"expected_head_sha": HEAD})),
        ]:
            with self.subTest(merge_state=merge_state, expected_head=expected_head, newer=newer):
                npm_seq = [("3.89.0", "sha512-one"), ("3.90.0" if newer else "3.89.0", "sha512-two" if newer else "sha512-one")]
                api_responses = [
                    [[PR]],
                    {"object": {"sha": BASE}},
                    {"merged": True, "sha": HEAD},
                ]
                with (
                    patch.object(sync, "latest_npm_release", side_effect=npm_seq),
                    patch.object(sync, "plan_update", return_value=(UPDATED, INFO)),
                    patch.object(sync, "api", side_effect=api_responses) as api,
                    patch.object(sync, "run", return_value=BASE),
                    patch.object(Path, "read_text", return_value=CURRENT),
                    patch.object(sync, "verify_head") as verify_head,
                    patch.object(sync, "reviewed_merge_state", return_value=merge_state),
                ):
                    sync.reconcile_merge(expected_head)
                    if expected_head == HEAD:
                        verify_head.assert_called_once()
                    else:
                        verify_head.assert_not_called()
                    writes = [call for call in api.call_args_list if call.kwargs.get("method") == "PUT"]
                    if write:
                        endpoint, data = write
                        self.assertEqual(1, len(writes))
                        self.assertTrue(writes[0].args[0].endswith(f"/{endpoint}"))
                        self.assertEqual(data, writes[0].kwargs["data"])
                    else:
                        self.assertEqual([], writes)

    def test_ensure_pr_rejects_foreign_author(self):
        with (
            patch.object(sync, "latest_npm_release", return_value=("3.89.0", "sha512-one")),
            patch.object(sync, "plan_update", return_value=(UPDATED, INFO)),
            patch.object(sync, "find_release_prs", return_value=[{**PR, "user": None}]),
            patch.object(sync, "run", return_value=BASE),
            patch.object(Path, "read_text", return_value=CURRENT),
        ):
            with self.assertRaisesRegex(ValueError, "Only automation's same-repository release PR"):
                sync.ensure_pr(dry_run=False)

    def test_wait_and_merge_exits_nonzero_on_deadline(self):
        with (
            patch.object(sync, "reconcile_merge", return_value=True) as reconcile,
            patch.object(sync, "run"),
            patch.object(sync.time, "sleep"),
            patch.object(sync.time, "monotonic", side_effect=[0, 1, sync.WAIT_SECONDS]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                sync.wait_and_merge(HEAD)
            self.assertIn("Timed out waiting for exact-head Ditto approval", str(ctx.exception))
            self.assertEqual(2, reconcile.call_count)


if __name__ == "__main__":
    unittest.main()
