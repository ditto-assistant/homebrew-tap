import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("UPDATER_SOURCE", ROOT / "scripts/update-formula.py"))
spec = importlib.util.spec_from_file_location("updater", SOURCE)
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class UpdateFormulaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "Formula").mkdir()
        self.formula = self.root / "Formula/heyditto.rb"
        self.original = (ROOT / "Formula/heyditto.rb").read_text()
        self.formula.write_text(self.original)
        self.commit = "a" * 40
        self.version = "3.88.0"
        self.package = {
            "name": "@heyditto/cli",
            "version": self.version,
            "license": "MIT",
            "bin": {"heyditto": "dist/entry.js"},
            "engines": {"node": "^22.23.4 || ^24.22.1 || ^26.12.1"},
            "dependencies": {"example": "1.0.0"},
        }
        self.dep_integrity = "sha512-" + base64.b64encode(b"x" * 64).decode()
        self.dep_resolved = "https://registry.npmjs.org/example/-/example-1.0.0.tgz"
        self.update_lock = {
            "version": 1,
            "bootstrap": 1,
            "name": "@heyditto/cli",
            "packageVersion": self.version,
            "packages": [
                {
                    "path": "node_modules/example",
                    "name": "example",
                    "version": "1.0.0",
                    "resolved": self.dep_resolved,
                    "integrity": self.dep_integrity,
                }
            ],
        }
        self.metadata = {
            "name": "@heyditto/cli",
            "version": self.version,
            "dist": {
                "tarball": f"https://registry.npmjs.org/@heyditto/cli/-/cli-{self.version}.tgz",
                "attestations": {
                    "url": f"https://registry.npmjs.org/-/npm/v1/attestations/@heyditto%2fcli@{self.version}"
                },
            },
        }
        # Main branch package-lock.json version intentionally lags behind npm under semantic-release.
        self.lock = {
            "packages": {
                "": {**self.package, "version": "3.78.2"},
                "node_modules/example": {
                    "version": "1.0.0",
                    "resolved": self.dep_resolved,
                    "integrity": self.dep_integrity,
                },
            }
        }

    def make_attestation(self, sha512_hex, commit=None, workflow_repo=None):
        statement = {
            "subject": [{"name": f"pkg:npm/%40heyditto/cli@{self.version}", "digest": {"sha512": sha512_hex}}],
            "predicate": {
                "buildDefinition": {
                    "externalParameters": {
                        "workflow": {
                            "repository": workflow_repo or "https://github.com/ditto-assistant/ditto-cli",
                            "path": ".github/workflows/publish.yml",
                            "ref": "refs/heads/main",
                        }
                    },
                    "resolvedDependencies": [
                        {
                            "uri": "git+https://github.com/ditto-assistant/ditto-cli@refs/heads/main",
                            "digest": {"gitCommit": commit or self.commit},
                        }
                    ],
                }
            },
        }
        return {
            "attestations": [
                {
                    "predicateType": "https://slsa.dev/provenance/v1",
                    "bundle": {
                        "dsseEnvelope": {
                            "payload": base64.b64encode(json.dumps(statement).encode()).decode()
                        }
                    },
                }
            ]
        }

    def run_update(self, bad_integrity=False, tag=None, include_update_lock=True, attestation_commit=None, workflow_repo=None):
        pkg_data = json.dumps(self.package).encode()
        lock_data = json.dumps(self.update_lock).encode()
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            info = tarfile.TarInfo("package/package.json")
            info.size = len(pkg_data)
            tar.addfile(info, io.BytesIO(pkg_data))
            if include_update_lock:
                uinfo = tarfile.TarInfo("package/dist/update-lock.json")
                uinfo.size = len(lock_data)
                tar.addfile(uinfo, io.BytesIO(lock_data))
        blob = archive.getvalue()
        digest = hashlib.sha512(blob).digest()
        self.metadata["dist"]["integrity"] = "sha512-" + base64.b64encode(digest).decode()
        if bad_integrity:
            self.metadata["dist"]["integrity"] = "sha512-invalid"
        attestation = self.make_attestation(digest.hex(), commit=attestation_commit, workflow_repo=workflow_repo)

        def fetch(url):
            if url.endswith(f"/{self.version}"):
                return json.dumps(self.metadata).encode()
            if url.endswith(".tgz"):
                return blob
            if "/attestations/" in url:
                return json.dumps(attestation).encode()
            if url.endswith("/package-lock.json"):
                return json.dumps(self.lock).encode()
            raise RuntimeError("unexpected URL: " + url)

        with patch.object(updater, "__file__", str(self.root / "scripts/update-formula.py")), \
             patch.object(sys, "argv", ["update-formula.py", self.version]), \
             patch.object(updater, "fetch", side_effect=fetch), \
             patch.object(updater, "release_commit", return_value=tag or self.commit, create=True), \
             patch("sys.stdout", new_callable=io.StringIO):
            updater.main()

    def test_valid_update_via_slsa_provenance_keeps_both_node_literals(self):
        self.run_update()
        updated = self.formula.read_text()
        self.assertEqual(updated.count("24.22.1"), 2)
        self.assertIn(self.commit + "/package-lock.json", updated)

    def test_valid_update_with_git_head_and_provenance(self):
        self.metadata["gitHead"] = self.commit
        self.run_update()
        self.assertIn(self.commit + "/package-lock.json", self.formula.read_text())

    def test_reject_bad_integrity(self):
        with self.assertRaisesRegex(ValueError, "integrity mismatch"):
            self.run_update(bad_integrity=True)
        self.assertEqual(self.formula.read_text(), self.original)

    def test_reject_tag_mismatch(self):
        with self.assertRaisesRegex(ValueError, "release tag"):
            self.run_update(tag="b" * 40)
        self.assertEqual(self.formula.read_text(), self.original)

    def test_reject_foreign_provenance_workflow(self):
        with self.assertRaisesRegex(ValueError, "SLSA provenance workflow identity mismatch"):
            self.run_update(workflow_repo="https://github.com/evil/ditto-cli")
        self.assertEqual(self.formula.read_text(), self.original)

    def test_reject_source_lock_mismatch(self):
        self.lock["packages"][""]["dependencies"] = {"example": "9.0.0"}
        with self.assertRaisesRegex(ValueError, "source lock mismatch"):
            self.run_update()
        self.assertEqual(self.formula.read_text(), self.original)

    def test_reject_update_lock_mismatch(self):
        self.update_lock["packages"][0]["integrity"] = "sha512-tampered"
        with self.assertRaisesRegex(ValueError, "update-lock does not match"):
            self.run_update()
        self.assertEqual(self.formula.read_text(), self.original)

    def test_changed_node_convention_requires_manual_review(self):
        self.package["engines"] = {"node": "^24.22.1 <25"}
        with self.assertRaisesRegex(ValueError, "review changed Node support manually"):
            self.run_update()
        self.assertEqual(self.formula.read_text(), self.original)

    def test_annotated_release_tag_uses_peeled_commit(self):
        tag = f"refs/tags/v{self.version}"
        result = subprocess.CompletedProcess([], 0, stdout=f"{'b'*40}\t{tag}\n{self.commit}\t{tag}^{{}}\n")
        with patch.object(updater.subprocess, "run", return_value=result):
            self.assertEqual(updater.release_commit(self.version), self.commit)


if __name__ == "__main__":
    unittest.main()
