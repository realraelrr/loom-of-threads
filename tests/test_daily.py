"""Representative boundaries of the daily view and the automatic download policy."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from knowledge_archive.core.assets import available_bytes, fetch, inspect_assets
from knowledge_archive.core.build import build
from knowledge_archive.core.entries import edit
from knowledge_archive.core.index import readonly, record_file
from knowledge_archive.core.store import Store, digest
from test_engine import example


class DailyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root)
        (self.root / "archive.toml").write_text('media_hosts=["example.com"]\nauto_media_bytes=32\n')
        self.data = example()

    def test_ttl_review_pin_and_history_share_one_rule(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        clock = int(now.timestamp())

        def fixed(path):
            db = readonly(path)
            db.create_function("strftime", 2, lambda fmt, arg: str(clock))
            return db

        for eid, ttl, days in [
            ("e30", "ephemeral", 30), ("e31", "ephemeral", 31),
            ("t90", "tactical", 90), ("t91", "tactical", 91),
            ("t104", "tactical", 104), ("t105", "tactical", 105),
            ("fresh", "ephemeral", 500), ("pin", "ephemeral", 500), ("fun", "leisure", 1),
        ]:
            target = deepcopy(self.data["entries"]["100"])
            record = deepcopy(self.data["records"]["demo:100"])
            record.update(created_at=(now - timedelta(days=days)).isoformat(), source_id=eid)
            self.data["records"][eid] = record
            target.update(record_id=eid, members=[eid])
            target["label"]["ttl"] = ttl
            self.data["entries"][eid] = target
        for key in ("e30", "e31"):
            self.data["records"][key].update(is_document=True, title=key)
        self.data["entries"]["fresh"]["label"]["reviewed_at"] = (now - timedelta(days=1)).isoformat()
        self.data["entries"]["pin"]["local"] = {"pinned": True}
        self.data["synthesis"]["1.1"].append("mixed example [#e30] [#e31]")
        self.store.save(self.data)
        before = digest(self.store.path)
        with (patch("knowledge_archive.core.build.readonly", side_effect=fixed),
              patch("knowledge_archive.core.build.time.time", return_value=clock)):
            build(self.store)
        self.assertEqual(digest(self.store.path), before)
        with closing(fixed(self.root / "view/archive.db")) as db:
            states = dict(db.execute("SELECT id,visibility FROM catalog"))
            self.assertEqual([states[k] for k in ("e30", "e31", "t90", "t91", "t104", "t105")],
                             ["active", "retired", "active", "review", "review", "retired"])
            self.assertEqual(states["fresh"], "active")
            self.assertEqual(states["pin"], "pinned")
            self.assertEqual(db.execute("SELECT needs_review FROM catalog WHERE id='pin'").fetchone(), (1,))
            ids = {r[0] for r in db.execute("SELECT id FROM daily_records")}
            self.assertFalse(ids & {"e31", "t105", "fun"})
        page = (self.root / "view/topics/topic-01.md").read_text()
        self.assertIn("待修订", page)
        self.assertNotIn("mixed example", page)
        articles = self.root / "view/articles"
        self.assertTrue((articles / record_file("e31")).is_file())
        self.assertNotIn(record_file("e31"), (articles / "README.md").read_text())
        self.assertIn(record_file("e30"), (articles / "README.md").read_text())
        self.assertIn("mixed example", (self.root / "view/history/topic-01.md").read_text())
        edit(self.store, "pin", {"hidden": True})
        build(self.store)
        with closing(fixed(self.root / "view/archive.db")) as db:
            self.assertEqual(db.execute("SELECT visibility FROM catalog WHERE id='pin'").fetchone(), ("hidden",))

    def test_quota_counts_retained_bytes_and_never_redownloads_deferred_video(self):
        self.store.media.mkdir()
        retained = self.store.media / "retained.jpg"
        retained.write_bytes(b"archived")
        image = b"\xff\xd8\xffimage"
        video = b"\x00\x00\x00\x18ftyp" + b"0" * 16
        for kind, path in [("video", "a.mp4"), ("image", "b.jpg")]:
            self.data["assets"][kind] = {"url": "https://example.com/" + path, "file": path, "kind": kind}
        self.store.save(self.data)

        def open_asset(request, timeout):
            kind, content = ("video", video) if request.full_url.endswith("mp4") else ("image", image)
            response = BytesIO(content)
            response.status = 200
            response.headers = Message()
            response.headers["Content-Type"] = kind + "/example"
            # Exercise streaming enforcement even in the absence of Content-Length.
            return response

        with patch("urllib.request.build_opener") as opener:
            requests = opener.return_value.open
            requests.side_effect = open_asset
            self.assertEqual(fetch(self.store, automatic=True)["deferred"], ["video"])
            self.assertEqual(requests.call_count, 2)
            self.assertEqual(available_bytes(self.store, self.store.config()), 16)
            self.assertFalse((self.store.media / "a.mp4").exists())
            self.assertEqual((self.store.media / "b.jpg").read_bytes(), image)
            self.assertEqual(inspect_assets(self.store, self.store.load(), self.store.config())["video"], "deferred")
            fetch(self.store, automatic=True)
            self.assertEqual(requests.call_count, 2)
            fetch(self.store, only={"video"})
            self.assertEqual((self.store.media / "a.mp4").read_bytes(), video)
            self.assertEqual(retained.read_bytes(), b"archived")

    def test_interruption_keeps_completed_download_even_at_budget_limit(self):
        for key in ("a", "b"):
            self.data["assets"][key] = {"url": f"https://example.com/{key}.png", "file": key, "kind": "image"}
        self.store.save(self.data)

        def response():
            stream = BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 8)
            stream.status = 200
            stream.headers = Message()
            stream.headers["Content-Type"] = "image/png"
            return stream

        with patch("urllib.request.build_opener") as opener:
            requests = opener.return_value.open
            requests.side_effect = [response(), KeyboardInterrupt(), response()]
            with self.assertRaises(KeyboardInterrupt):
                fetch(self.store, automatic=True)
            self.assertIn("sha256", self.store.load()["assets"]["a"])
            fetch(self.store, automatic=True)
            self.assertEqual([c.args[0].full_url.rsplit("/", 1)[-1] for c in requests.call_args_list],
                             ["a.png", "b.png", "b.png"])
            self.assertEqual(available_bytes(self.store, self.store.config()), 0)
