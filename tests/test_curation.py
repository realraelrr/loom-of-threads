import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from knowledge_archive.cli import main
from knowledge_archive.core.store import Store
from test_engine import example


class CurationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root)
        self.data = example()
        self.data["taxonomy"][0]["subtopics"].append({"id": "1.2", "name": "Moved"})
        self.store.save(self.data)
        self.request = self.root / "request.json"

    def invoke(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--root", str(self.root), *args])
        self.assertEqual(code, expected, err.getvalue())
        return json.loads(out.getvalue() if code == 0 else err.getvalue())

    def test_batch_moves_cited_entry_and_repairs_topics_in_one_save(self):
        request = {
            "reason": "Move the example with its citation",
            "labels": {"100": {"l2": "1.2"}},
            "synthesis": {"1.1": [], "1.2": ["See [#100]"]},
        }
        self.request.write_text(json.dumps(request))
        receipt = self.invoke("curate", str(self.request))
        self.assertEqual(receipt["reason"], request["reason"])
        self.assertEqual(receipt["edits"][0]["before"], self.data["entries"]["100"]["label"])
        self.assertEqual(receipt["edits"][0]["after"], self.store.load()["entries"]["100"]["label"])
        self.assertEqual(self.store.load()["synthesis"], request["synthesis"])
        self.assertEqual(receipt["edits"][-1], {"l2": "1.2", "before": None, "after": ["See [#100]"]})
        repeated = self.invoke("curate", str(self.request))
        self.assertTrue(all(edit["before"] == edit["after"] for edit in repeated["edits"]))

    def test_invalid_final_reference_leaves_batch_unapplied(self):
        self.request.write_text(json.dumps({"labels": {"100": {"l2": "1.2"}}}))
        self.assertIn("Invalid synthesis reference", self.invoke("curate", str(self.request), expected=1)["error"])
        self.assertEqual(self.store.load(), self.data)

    def test_invalid_review_timestamp_rolls_back_label_and_synthesis(self):
        for value in (False, 0, [], {}):
            with self.subTest(value=value):
                self.request.write_text(json.dumps({
                    "labels": {"100": {"reviewed_at": value}},
                    "synthesis": {"1.1": []},
                }))
                self.assertIn("Timestamp", self.invoke("curate", str(self.request), expected=1)["error"])
                self.assertEqual(self.store.load(), self.data)

    def test_single_label_command_preserves_existing_note_and_response(self):
        before = self.data["entries"]["100"]["label"]
        before["note"] = "keep"
        self.store.save(self.data)
        result = self.invoke("label", "100", "--l2", "1.1", "--ttl", "evergreen")
        self.assertEqual(result, {"entry": "100", "label": before})

    def test_due_only_skips_media_and_regular_audit_keeps_its_contract(self):
        with patch("knowledge_archive.cli.archive_pending", side_effect=AssertionError("unnecessary media scan")):
            self.assertEqual(self.invoke("audit", "--due-only"), {"due": []})
        self.assertIn("pending", self.invoke("audit"))
