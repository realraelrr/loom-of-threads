from contextlib import closing
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from knowledge_archive.core.store import Store, digest
from knowledge_archive.core.model import validate, pending
from knowledge_archive.core.build import build, record_file
from knowledge_archive.adapters.x.content import inline, asset


def example():
    return {
        "schema_version": 1,
        "taxonomy": [
            {
                "id": "01",
                "name": "Examples",
                "subtopics": [{"id": "1.1", "name": "Basics"}],
            }
        ],
        "records": {
            "demo:100": {
                "source": "demo",
                "source_id": "100",
                "title": "Test",
                "created_at": "2026-01-01T00:00:00Z",
                "url": "https://example.com/100",
                "author": {"id": "1", "name": "Example", "handle": "example"},
                "blocks": [{"kind": "markdown", "text": "Source evidence"}],
                "coverage": "observed",
                "issues": [],
            }
        },
        "entries": {
            "100": {
                "record_id": "demo:100",
                "members": ["demo:100"],
                "context": [],
                "collections": ["manual"],
                "label": {"l2": "1.1", "ttl": "evergreen", "status": "active"},
                "capture_state": "observed",
            }
        },
        "assets": {},
        "synthesis": {"1.1": ["See [#100]"]},
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "archive.toml").write_text(
            'title="Example"\nmedia_hosts=["example.com"]\n'
        )
        self.store = Store(self.root)
        self.data = example()
        self.store.save(self.data)

    def tearDown(self):
        self.tmp.cleanup()

    def test_generic_source_build_and_database(self):
        build(self.store)
        with closing(sqlite3.connect(self.root / "view/archive.db")) as c:
            self.assertEqual(
                c.execute("SELECT body FROM entries").fetchone()[0], "Source evidence"
            )
        self.assertTrue((self.root / "view/README.md").is_file())

    def test_search_attributes_quote_to_its_source_and_keeps_reading_context(self):
        parent = self.data["records"]["demo:100"]
        parent["blocks"].append({"kind": "quote", "record_id": "demo:200"})
        self.data["records"]["demo:200"] = {
            **parent,
            "source_id": "200",
            "url": "https://example.com/200",
            "author": {"handle": "quoted"},
            "title": "",
            "blocks": [{"kind": "markdown", "text": "A unique quoted passage"}],
        }
        self.store.save(self.data)
        build(self.store)

        repo = Path(__file__).resolve().parents[1]
        search = repo / "skills/knowledge-search/scripts/search.py"
        output = subprocess.check_output(
            [sys.executable, search, "--root", self.root, "unique quoted"], text=True
        )
        results = json.loads(output)["results"]
        self.assertEqual([row["id"] for row in results], ["demo:200"])
        self.assertEqual(results[0]["author_handle"], "quoted")
        self.assertEqual(results[0]["entries"], [])
        view = self.root / "view"
        self.assertTrue(
            Path(results[0]["local_file"]).samefile(view / "records" / record_file("demo:200"))
        )
        with closing(sqlite3.connect(view / "archive.db")) as db:
            parent_body = db.execute("SELECT body FROM records WHERE id='demo:100'").fetchone()[0]
            self.assertEqual(parent_body, "Source evidence")
            entry_body = db.execute("SELECT body FROM entries WHERE id='100'").fetchone()[0]
            self.assertIn("> A unique quoted passage", entry_body)
        for page in (view / "records" / record_file("demo:100"), view / "topics/topic-01.md"):
            self.assertIn("> A unique quoted passage", page.read_text())

    def test_article_index_and_previous_paths_link_to_the_full_record(self):
        record = self.data["records"]["demo:100"]
        record.update(is_document=True, title="A [guide]\n& notes")
        self.store.save(self.data)
        view = self.root / "view"
        filename = record_file("demo:100")
        bookmark = view / "articles" / filename
        bookmark.parent.mkdir(parents=True)
        bookmark.write_text("Previous copy of the full article")
        build(self.store)

        link = rf"[A \[guide\] &amp; notes](../records/{filename})"
        self.assertEqual(bookmark.read_text().strip(), link)
        self.assertIn(link, (view / "articles/README.md").read_text())
        self.assertIn("Source evidence", (view / "records" / filename).read_text())
        for page in (view / "README.md", view / "AGENTS.md"):
            self.assertIn("[文章目录](articles/README.md)", page.read_text())

    def test_fixed_view_reuses_unchanged_files_and_removes_obsolete_outputs(self):
        build(self.store)
        view = self.root / "view"
        self.assertFalse(view.is_symlink())
        doc = next((view / "records").glob("*.md"))
        before = doc.stat().st_mtime_ns
        obsolete = view / "records/obsolete.md"
        obsolete.write_text("old output")
        manifest = view / "manifest.json"
        generated = json.loads(manifest.read_text())
        from knowledge_archive.core.store import digest
        generated["files"]["records/obsolete.md"] = digest(obsolete)
        manifest.write_text(json.dumps(generated))
        personal = view / "records/unrelated.md"
        personal.write_text("not a generated file")
        build(self.store)
        self.assertEqual(doc.stat().st_mtime_ns, before)
        self.assertFalse(obsolete.exists())
        self.assertTrue(personal.exists())
        self.assertFalse((self.store.runtime / "builds").exists())
        self.assertFalse(any(p.is_symlink() for p in view.rglob("*")))

    def test_publish_failure_can_be_repaired_by_next_build(self):
        build(self.store)
        self.data["records"]["demo:100"]["title"] = "Updated"
        self.store.save(self.data)
        with patch("knowledge_archive.core.build.shutil.copyfile", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                build(self.store)
        build(self.store)
        doc = next((self.root / "view/records").glob("*.md")).read_text()
        self.assertIn("Updated", doc)
        self.assertFalse(list((self.root / "view").rglob("*.tmp")))

    def test_failed_build_keeps_previous_generation(self):
        build(self.store)
        old = (self.root / "view/archive.db").read_bytes()
        with patch(
            "knowledge_archive.core.build.make_db", side_effect=OSError("disk failure")
        ):
            with self.assertRaises(OSError):
                build(self.store)
        self.assertEqual((self.root / "view/archive.db").read_bytes(), old)
        self.assertTrue((self.root / "view/archive.db").is_file())

    def test_changed_source_during_build_is_not_published(self):
        build(self.store)
        old = (self.root / "view/archive.db").read_bytes()
        from knowledge_archive.core.build import make_db

        def change(*args):
            make_db(*args)
            self.data["records"]["demo:100"]["title"] = "edited"
            self.store.save(self.data)

        with patch("knowledge_archive.core.build.make_db", side_effect=change):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                build(self.store)
        self.assertEqual((self.root / "view/archive.db").read_bytes(), old)

    def test_compare_and_swap_preserves_concurrent_edit(self):
        original = digest(self.store.path)
        self.data["synthesis"]["1.1"] = []
        self.store.save(self.data)
        with self.assertRaises(RuntimeError):
            self.store.save(example(), original)
        self.assertEqual(self.store.load()["synthesis"]["1.1"], [])

    def test_duplicate_taxonomy_and_broken_citation_fail(self):
        self.data["taxonomy"][0]["subtopics"].append({"id": "1.1", "name": "Duplicate"})
        with self.assertRaisesRegex(ValueError, "Duplicate L2"):
            validate(self.data)
        self.data = example()
        self.data["synthesis"]["1.1"] = ["See [#missing]"]
        with self.assertRaisesRegex(ValueError, "reference"):
            validate(self.data)

    def test_unlabeled_entries_remain_pending_on_every_check(self):
        self.data["entries"]["100"]["label"] = None
        self.assertEqual(pending(self.data)["need_labels"], ["100"])
        self.assertEqual(pending(self.data)["need_labels"], ["100"])

    def test_shared_url_is_one_asset_and_paths_cannot_escape(self):
        assets = {}
        first = asset(assets, "https://example.com/a.jpg", "image", "first.jpg")
        second = asset(assets, "https://example.com/a.jpg", "image", "second.jpg")
        self.assertEqual(first, second)
        self.assertEqual(len(assets), 1)
        with self.assertRaises(ValueError):
            self.store.asset_path({"file": "../outside"})

    def test_strikethrough_and_unicode_link_content_survive(self):
        self.assertEqual(
            inline("withdrawn", [{"style": "Strikethrough", "offset": 0, "length": 9}]),
            "<del>withdrawn</del>",
        )
        self.assertEqual(
            inline(
                "👉 link",
                [],
                [{"key": 0, "offset": 2, "length": 4}],
                {"0": {"type": "LINK", "data": {"url": "https://example.com"}}},
            ),
            '👉 <a href="https://example.com">link</a>',
        )

    def test_unverified_media_has_no_local_link_and_does_not_block_text(self):
        key = asset(self.data["assets"], "https://example.com/a.jpg", "image")
        self.data["records"]["demo:100"]["blocks"].append(
            {"kind": "image", "asset": key}
        )
        self.store.save(self.data)
        self.assertEqual(build(self.store)["unavailable"], {key: "missing"})
        page = next((self.root / "view/records").glob("*.md")).read_text()
        self.assertIn("https://example.com/a.jpg", page)
        self.assertNotIn("../../media/", page)
        self.assertTrue((self.root / "view/archive.db").is_file())


if __name__ == "__main__":
    unittest.main()
