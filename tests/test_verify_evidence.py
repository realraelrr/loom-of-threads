from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from knowledge_archive.cli import main
from knowledge_archive.core.store import Store


class VerifyEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.captures = self.root / "raw/evidence/captures"
        self.records = {}
        self.save()

    def save(self):
        self.store.save({"schema_version": 1, "records": self.records})

    def bundle(self, body=b'{"records": []}'):
        # Reproduce the v0.4 address independently, including exact JSON formatting.
        files = {"obs.json": body, "report.json": b'{"observation_files":["obs.json"]}'}
        manifest = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
        fingerprint = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        path = self.captures / fingerprint
        path.mkdir(parents=True)
        for name, content in files.items():
            (path / name).write_bytes(content)
        return path

    def verify(self, expected_code):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--root", str(self.root), "verify-evidence"])
        self.assertEqual(code, expected_code, output.getvalue())
        return json.loads(output.getvalue())

    def test_empty_archive_creates_no_capture_directory_or_lock(self):
        self.records = {
            "x:1": {"source": "x", "coverage": "partial"},
            "other:1": {"source": "other", "evidence": {"provider": "other"}},
        }
        self.save()
        self.assertEqual(self.verify(0)["issues"], [])
        self.assertFalse(self.captures.exists())
        self.assertFalse(self.store.runtime.exists())

    def test_historical_bundle_checked_with_current_references_and_missing_bundle(self):
        historical = self.bundle()
        current = self.bundle(b"current")
        missing = "a" * 64
        self.records = {
            "x:2": {"source": "x", "evidence": current.relative_to(self.root).as_posix()},
            "x:1": {"source": "x", "evidence": current.relative_to(self.root).as_posix()},
            "x:3": {"source": "x", "evidence": f"raw/evidence/captures/{missing}"},
        }
        self.save()
        (current / "obs.json").write_bytes((historical / "obs.json").read_bytes())
        (historical / "obs.json").unlink()
        original = self.store.path.read_bytes()
        result = self.verify(2)
        self.assertEqual(result["scanned_bundles"], 2)
        self.assertEqual(result["referenced_bundles"], 2)
        issues = {x["expected"]: x for x in result["issues"]}
        self.assertEqual(set(issues), {current.name, historical.name, missing})
        self.assertEqual(issues[current.name]["actual"], historical.name)
        self.assertEqual(issues[current.name]["record_ids"], ["x:1", "x:2"])
        self.assertEqual(issues[historical.name]["record_ids"], [])
        self.assertIn("obs.json", issues[historical.name]["detail"])
        self.assertIsNone(issues[missing]["actual"])
        self.assertEqual(issues[missing]["record_ids"], ["x:3"])
        self.assertEqual(self.store.path.read_bytes(), original)
        self.assertFalse((historical / "obs.json").exists())
        self.assertFalse(self.store.runtime.exists())

    def test_rejects_unsafe_references_manifest_and_symlinks(self):
        baseline = self.bundle()
        malformed = self.bundle(b"malformed manifest")
        (malformed / "report.json").write_bytes(b'{"observation_files":["../outside"]}')
        symlink_file = self.bundle(b"symlink file")
        (symlink_file / "obs.json").unlink()
        (symlink_file / "obs.json").symlink_to(baseline / "obs.json")
        symlink_dir = self.captures / ("b" * 64)
        symlink_dir.symlink_to(baseline, target_is_directory=True)
        self.records = {
            "x:1": {"source": "x", "evidence": "../outside"},
            "x:2": {"source": "x", "coverage": "observed"},
        }
        self.save()
        issues = self.verify(2)["issues"]
        self.assertEqual(len(issues), 5)
        self.assertEqual({r for i in issues for r in i["record_ids"]}, set(self.records))
        bundles = {i["expected"]: i for i in issues if i["expected"]}
        self.assertIn("relative filenames", bundles[malformed.name]["detail"])
        self.assertIsNone(bundles[symlink_dir.name]["actual"])
        self.assertIsNone(bundles[symlink_file.name]["actual"])
        self.assertNotIn(baseline.name, bundles)

    def test_symlinked_evidence_parent_is_reported_without_scanning(self):
        bundle = self.bundle()
        self.records = {"x:1": {"source": "x", "evidence": bundle.relative_to(self.root).as_posix()}}
        self.save()
        outside = self.root / "elsewhere"
        self.captures.parent.rename(outside)
        self.captures.parent.symlink_to(outside, target_is_directory=True)
        result = self.verify(2)
        self.assertEqual(result["scanned_bundles"], 0)
        self.assertEqual(result["issues"][0]["record_ids"], ["x:1"])


if __name__ == "__main__":
    unittest.main()
