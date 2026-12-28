from copy import deepcopy
import fcntl
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from knowledge_archive.adapters.x.capture import BrowserUnavailable, CaptureError, ChromeDevTools, capture_thread
from knowledge_archive.adapters.x.ingest import ingest
from knowledge_archive.adapters.x.sync import _archived_recent_ids, sync
from knowledge_archive.core.store import Store, atomic_json, digest, load_json
from test_engine import example
from test_capture import Browser, observation
from test_ingest import source


def collection_frame(collection, ids, profile="example"):
    return {
        "schema_version": 1,
        "profile": profile,
        "collection": collection,
        "page_url": f"https://x.com/{profile}/{collection}",
        "page_state": "content",
        "issues": [],
        "visible_ids": ids,
        "selected_ids": ids,
    }


class CollectionBrowser:
    def __init__(self, **observations):
        self.observations = {name: iter(frames) for name, frames in observations.items()}
        self.pages = {}
        self.events = []
        self.next_page = 1

    def call(self, tool, *args):
        if tool == "new_page":
            collection = args[0].rsplit("/", 1)[-1]
            self.pages[self.next_page] = collection
            self.next_page += 1
            self.events.append(("open", collection))
        elif tool == "close_page":
            del self.pages[int(args[0])]
        elif tool != "list_pages":
            raise AssertionError(tool)
        return {"pages": [{"id": page} for page in self.pages]}

    def evaluate(self, page, script):
        if "Object.defineProperty" in script:
            return {"owned": True}
        collection = self.pages[page]
        self.events.append(("observe", collection))
        result = next(self.observations[collection])
        if isinstance(result, BaseException):
            raise result
        return result if isinstance(result, dict) else collection_frame(collection, result)

    def owns_page(self, page, token):
        return page in self.pages


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "archive.toml").write_text(
            'title="Demo"\n[sources.x]\nprofile="example"\ncollections=["likes","reposts"]\n'
        )
        self.store = Store(self.root)
        data = example()
        template = data["records"].pop("demo:100")
        data["entries"] = {}
        data["synthesis"] = {}
        for tid in ("100", "101", "102"):
            record = deepcopy(template)
            record.update(
                source="x", source_id=tid, url="https://x.com/example/status/" + tid
            )
            data["records"]["x:" + tid] = record
            data["entries"][tid] = {
                "record_id": "x:" + tid,
                "members": ["x:" + tid],
                "context": [],
                "collections": ["likes"],
                "capture_state": "legacy",
                "label": {"l2": "1.1", "ttl": "evergreen", "status": "active"},
            }
        self.store.save(data)
        self.seen = []

    def tearDown(self):
        self.tmp.cleanup()

    def discovery(self, client, profile, collection, output, known_ids, **kwargs):
        output.mkdir()
        report = {"ids": [], "status": "observed", "stop_reason": "known_overlap"}
        atomic_json(output / "report.json", report)
        return report

    def capture(self, client, tid, output, *args, **kwargs):
        self.seen.append((tid, kwargs["resume"]))
        output.mkdir(exist_ok=True)
        atomic_json(output / "checkpoint.json", {"selected_id": tid})
        report = {"selected_id": tid, "status": "partial", "visits": []}
        atomic_json(output / "report.json", report)
        return report

    def ingest(self, store, directory, collections, **options):
        tid = load_json(directory / "report.json")["selected_id"]
        data = store.load()
        entry = data["entries"][tid]
        entry["capture_state"] = "partial"
        entry["collections"] = list(dict.fromkeys([*entry["collections"], *collections]))
        store.save(data)
        return {"entry": tid, "capture_state": entry["capture_state"]}

    def run_sync(self, **kwargs):
        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery
            ),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=self.capture,
            ),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            return sync(self.store, object(), **kwargs)

    def add_observed_relations(self, ids, collections):
        data = self.store.load()
        for tid in ids:
            rid = "x:" + tid
            data["records"][rid] = {**data["records"]["x:100"], "source_id": tid}
            data["entries"][tid] = {
                **data["entries"]["100"], "record_id": rid, "members": [rid],
                "capture_state": "observed", "collections": collections,
            }
        self.store.save(data)

    def save_discovery_evidence(self, collection, frames, *, report_name="legacy"):
        directory = self.root / "raw/evidence/discovery" / report_name / (collection + "-example")
        directory.mkdir(parents=True)
        report = {
            "schema_version": 1, "profile": "example", "collection": collection,
            "status": "partial", "ids": [], "observation_files": [], "observation_hashes": {},
        }
        for i, frame in enumerate(frames):
            name = f"observation-{i:04}.json"
            atomic_json(directory / name, frame)
            report["ids"].extend(frame["selected_ids"])
            report["observation_files"].append(name)
            report["observation_hashes"][name] = digest(directory / name)
        atomic_json(directory / "report.json", report)
        return directory

    def test_recent_uses_verified_second_relation_and_leaves_history_untouched(self):
        known = [str(i) for i in range(200, 220)]
        self.add_observed_relations(known, ["likes", "reposts"])
        self.add_observed_relations(["500"], ["likes"])
        scans = {"reposts": {"known_ids": [], "depth": 40}}
        state = {"schema_version": 1, "profile": "example", "attempts": {},
                 "pending": {"700": ["likes"]}, "scans": scans,
                 "recent": {"likes": known, "reposts": known}}
        path = self.root / "raw/sync-state.json"
        atomic_json(path, state)
        browser = CollectionBrowser(likes=[known], reposts=[["500", *known]])
        with patch("knowledge_archive.adapters.x.sync.capture_thread",
                   side_effect=AssertionError("unnecessary detail")):
            result = sync(self.store, browser, recent_only=True)
        self.assertEqual(result["linked_without_capture"], ["500"])
        self.assertEqual(result["processed_this_invocation"], 0)
        self.assertEqual(result["remaining_recent"], 0)
        self.assertEqual(load_json(path)["pending"], {"700": ["likes"]})
        self.assertEqual(load_json(path)["scans"], scans)
        entry = self.store.load()["entries"]["500"]
        self.assertEqual(entry["collections"], ["likes", "reposts"])
        self.assertTrue((self.root / entry["collection_evidence"]["reposts"] / "report.json").exists())
        self.assertNotIn("curation_dirty", entry)

    def test_unreadable_neighbour_does_not_discard_explicit_action_or_advance_head(self):
        frame = collection_frame("likes", ["300"])
        frame["issues"] = ["unresolved_viewer_action"]
        browser = CollectionBrowser(likes=[frame], reposts=[[str(i) for i in range(200, 220)]])
        known = [str(i) for i in range(200, 220)]
        self.add_observed_relations(known, ["likes", "reposts"])
        path = self.root / "raw/sync-state.json"
        atomic_json(path, {"schema_version": 1, "profile": "example", "attempts": {}, "pending": {},
                           "recent": {"likes": known, "reposts": known}})
        with patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")) as capture:
            result = sync(self.store, browser, recent_only=True)
        self.assertEqual(capture.call_args.args[1], "300")
        self.assertEqual(load_json(path)["pending"], {"300": ["likes"]})
        self.assertEqual(load_json(path)["recent"]["likes"], known)
        self.assertFalse(result["discoveries"]["likes"]["recent_observed"])
        self.assertFalse(result["recent_no_changes"])

    def test_interrupted_daily_entry_uses_same_single_slot(self):
        known = [str(i) for i in range(200, 220)]
        self.add_observed_relations(known, ["likes", "reposts"])
        path = self.root / "raw/sync-state.json"
        atomic_json(path, {"schema_version": 1, "profile": "example", "attempts": {}, "pending": {},
                           "recent": {"likes": known, "reposts": known}})
        browser = CollectionBrowser(likes=[["900", "901", *known]], reposts=[known])
        run_id = "f" * 32

        def interrupted(client, tid, output, **kwargs):
            output.mkdir()
            atomic_json(output / "checkpoint.json", {"selected_id": tid})
            raise KeyboardInterrupt()

        with (patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=interrupted),
              self.assertRaises(KeyboardInterrupt)):
            sync(self.store, browser, run_id=run_id, recent_only=True, max_entries=1)
        with patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")) as capture:
            sync(self.store, object(), resume=run_id, recent_only=True, max_entries=30)
        capture.assert_called_once()
        self.assertEqual(capture.call_args.args[1], "900")
        self.assertTrue(capture.call_args.kwargs["resume"])

    def test_recent_interruption_cannot_renew_budget_or_redo_heads(self):
        known = [str(i) for i in range(200, 220)]
        self.add_observed_relations(known, ["likes", "reposts"])
        path = self.root / "raw/sync-state.json"
        atomic_json(path, {"schema_version": 1, "profile": "example", "attempts": {}, "pending": {},
                           "recent": {"likes": known, "reposts": known}})
        browser = CollectionBrowser(likes=[["900", "901", *known]], reposts=[known])
        run_id = "e" * 32
        with (patch("knowledge_archive.adapters.x.sync.capture_thread",
                    side_effect=[RuntimeError("transport"), KeyboardInterrupt()]),
              self.assertRaises(KeyboardInterrupt)):
            sync(self.store, browser, run_id=run_id, recent_only=True, max_entries=2, max_seconds=90)
        progress = self.store.runtime / "sync" / run_id / "run.json"
        record = load_json(progress)
        self.assertEqual(len(record["failures"]), 1)
        record["elapsed_seconds"] = 80
        atomic_json(progress, record)
        with patch("knowledge_archive.adapters.x.sync.capture_thread",
                   side_effect=RuntimeError("transport")) as capture:
            result = sync(self.store, object(), resume=run_id, recent_only=True, max_entries=30, max_seconds=1800)
        self.assertEqual(result["processed_this_invocation"], 1)
        self.assertLessEqual(capture.call_args.kwargs["max_seconds"], 10)
        self.assertNotEqual(capture.call_args.args[1], record["failures"][0]["id"])

    def test_legacy_evidence_seeds_only_reachable_verified_relations(self):
        known = [str(i) for i in range(200, 220)]
        self.add_observed_relations(known, ["likes", "reposts"])
        self.save_discovery_evidence("likes", [collection_frame("likes", [*known, "999"])])
        corrupt = self.save_discovery_evidence("reposts", [collection_frame("reposts", known)])
        atomic_json(corrupt / "observation-0000.json", collection_frame("reposts", ["100"]))
        self.save_discovery_evidence(
            "reposts", [collection_frame("reposts", known, profile="other")],
            report_name="other",
        )
        self.assertEqual(
            _archived_recent_ids(self.store, "example", "reposts", {*known, "100"}, 30),
            set(),
        )
        browser = CollectionBrowser(likes=[known], reposts=[known])
        with (
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=self.capture),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            result = sync(self.store, browser, max_entries=1, scan_scrolls=0)
        self.assertTrue(result["discoveries"]["likes"]["recent_observed"])
        self.assertEqual(result["discoveries"]["likes"]["new_count"], 0)
        self.assertFalse(result["discoveries"]["reposts"]["recent_observed"])
        self.assertEqual(result["discoveries"]["reposts"]["new_count"], 0)
        self.assertFalse(result["recent_no_changes"])
        self.assertNotIn("999", load_json(self.root / "raw/sync-state.json")["recent"]["likes"])
        self.assertEqual(result["curation_entry_ids"], [])

    def test_both_heads_precede_history_and_new_repost_of_liked_post_is_prioritized(self):
        recent = [str(i) for i in range(200, 220)]
        older = [str(i) for i in range(300, 320)]
        self.add_observed_relations([*recent, *older], ["likes", "reposts"])
        self.add_observed_relations(["600"], ["likes"])
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "pending": {}, "attempts": {},
            "recent": {"likes": recent, "reposts": recent},
            "scans": {"likes": {"known_ids": older, "depth": 2}},
        })
        browser = CollectionBrowser(
            likes=[recent, ["777"], older], reposts=[["600", *recent]],
        )
        with (
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=self.capture),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            result = sync(self.store, browser, max_entries=1, scan_scrolls=1)
        self.assertEqual(browser.events, [
            ("open", "likes"), ("observe", "likes"),
            ("open", "reposts"), ("observe", "reposts"),
            ("observe", "likes"), ("observe", "likes"),
        ])
        self.assertFalse(browser.pages)
        self.assertTrue(result["discoveries"]["reposts"]["recent_observed"])
        self.assertEqual(result["discoveries"]["reposts"]["new_count"], 1)
        self.assertEqual(result["discoveries"]["likes"]["count"], 41)
        self.assertEqual(self.seen, [("600", False)])
        self.assertEqual(result["curation_entry_ids"], [])
        state = load_json(state_path)
        self.assertEqual(state["pending"], {"777": ["likes"]})
        self.assertIn("600", state["recent"]["reposts"])
        self.assertNotIn("likes", state["scans"])

    def test_first_head_queue_survives_interruption_before_other_head_and_resume(self):
        recent = [str(i) for i in range(200, 220)]
        self.add_observed_relations(recent, ["likes", "reposts"])
        self.add_observed_relations(["600"], ["reposts"])
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "pending": {}, "attempts": {},
            "recent": {"likes": recent, "reposts": recent},
            "scans": {"likes": {"known_ids": recent, "depth": 2}},
        })
        run_id = "a" * 32
        interrupted = CollectionBrowser(
            likes=[["600", *recent]], reposts=[KeyboardInterrupt()],
        )
        with self.assertRaises(KeyboardInterrupt):
            sync(self.store, interrupted, run_id=run_id)
        self.assertFalse(interrupted.pages)
        saved = load_json(state_path)
        self.assertEqual(saved["pending"], {"600": ["likes"]})
        self.assertIn("600", saved["recent"]["likes"])
        self.assertEqual(saved["scans"]["likes"]["depth"], 2)
        resumed = CollectionBrowser(
            likes=[["600", *recent], ["600", *recent], ["600", *recent]],
            reposts=[recent],
        )
        with (
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=self.capture),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            result = sync(self.store, resumed, resume=run_id, max_entries=1, scan_scrolls=1)
        self.assertEqual(result["discoveries"]["likes"]["new_count"], 0)
        self.assertTrue(result["recent_no_changes"])
        self.assertEqual(self.seen, [("600", False)])

    def test_unbridged_clean_head_seeds_next_round_without_replacing_history(self):
        recent = [str(i) for i in range(200, 220)]
        unseen = [str(i) for i in range(300, 345)]
        self.add_observed_relations(recent, ["likes", "reposts"])
        state_path = self.root / "raw/sync-state.json"
        history = {"known_ids": recent, "depth": 1}
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "pending": {}, "attempts": {},
            "recent": {"likes": recent, "reposts": recent},
            "scans": {"likes": history},
        })
        with patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")):
            first = sync(self.store, CollectionBrowser(likes=[unseen, unseen], reposts=[recent]),
                         max_entries=1, scan_scrolls=0)
            self.assertFalse(first["recent_no_changes"])
            self.assertFalse(first["discoveries"]["likes"]["recent_observed"])
            self.assertEqual(first["discoveries"]["likes"]["new_count"], len(unseen))
            saved = load_json(state_path)
            self.assertEqual(saved["recent"]["likes"], unseen[:40])
            self.assertEqual(saved["scans"]["likes"], history)
            self.assertEqual(set(saved["pending"]), set(unseen))

            second = sync(self.store, CollectionBrowser(likes=[unseen, unseen], reposts=[recent]),
                          max_entries=1, scan_scrolls=0)
            self.assertTrue(second["recent_no_changes"])
            self.assertTrue(second["discoveries"]["likes"]["recent_observed"])
            self.assertEqual(second["discoveries"]["likes"]["new_count"], 0)
            self.assertEqual(second["discoveries"]["likes"]["status"], "partial")
            self.assertEqual(load_json(state_path)["scans"]["likes"], history)

    def test_unbridged_head_with_extraction_failure_does_not_seed_next_round(self):
        old = [str(i) for i in range(200, 220)]
        unseen = [str(i) for i in range(300, 320)]
        self.add_observed_relations(old, ["likes", "reposts"])
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "pending": {}, "attempts": {},
            "recent": {"likes": old, "reposts": old},
        })
        invalid = {**collection_frame("likes", ["999"]), "issues": ["unresolved_tweet_element"]}
        browser = CollectionBrowser(likes=[unseen, invalid], reposts=[old])
        with patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")):
            result = sync(self.store, browser, max_entries=1, scan_scrolls=1)
        self.assertFalse(result["discoveries"]["likes"]["recent_observed"])
        self.assertEqual(result["discoveries"]["likes"]["recent_count"], len(unseen))
        self.assertEqual(load_json(state_path)["recent"]["likes"], old)

    def test_history_continues_unresolved_head_and_recovers_from_lost_recent_anchor(self):
        recent = [str(i) for i in range(200, 220)]
        older = [str(i) for i in range(300, 320)]
        self.add_observed_relations([*recent, *older], ["likes", "reposts"])
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "pending": {}, "attempts": {},
            "recent": {"likes": recent, "reposts": recent},
            "scans": {"likes": {"known_ids": older, "depth": 2}},
        })
        browser = CollectionBrowser(
            likes=[recent[1:], ["777"], ["778"], older], reposts=[recent],
        )
        with patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")):
            result = sync(self.store, browser, max_entries=1, scan_scrolls=1)
        self.assertEqual(browser.events, [
            ("open", "likes"), ("observe", "likes"), ("observe", "likes"),
            ("open", "reposts"), ("observe", "reposts"),
            ("observe", "likes"), ("observe", "likes"),
        ])
        likes = result["discoveries"]["likes"]
        self.assertTrue(likes["recent_observed"])
        self.assertEqual(likes["new_count"], 2)
        self.assertFalse(result["recent_no_changes"])
        saved = load_json(state_path)
        self.assertEqual(saved["pending"], {"777": ["likes"], "778": ["likes"]})
        self.assertEqual(saved["recent"]["likes"], [*recent[1:], "777", "778", *older[:-1]])
        self.assertNotIn("likes", saved["scans"])

    def verify_import_interruption(self, committed):
        data = self.store.load()
        data["entries"]["101"]["label"] = None  # Unrelated legacy curation backlog.
        self.store.save(data)
        before = digest(self.store.path)
        obs = observation(ids=("100",), target="100")
        record = source()
        record["media"] = [{"type": "photo", "image_url": "https://example.com/image.jpg"}]
        obs["records"] = [record]
        run_id = "b" * 32
        replace = os.replace

        def interrupt_at_archive_replace(source_path, target):
            if Path(target) != self.store.path:
                return replace(source_path, target)
            if committed:
                replace(source_path, target)
            raise KeyboardInterrupt()

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.core.store.os.replace", side_effect=interrupt_at_archive_replace),
        ):
            with self.assertRaises(KeyboardInterrupt):
                sync(self.store, Browser([obs] * 3), max_entries=1, run_id=run_id)
        path = self.root / ".archive/sync" / run_id / "run.json"
        run = load_json(path)
        marker = run["pending_import"]
        self.assertNotIn("curation_entry_ids", run)
        self.assertEqual(marker["curation_entry_ids"], ["100"])
        self.assertEqual(len(marker["new_asset_ids"]), 1)
        self.assertTrue(marker["archive_changed"])
        self.assertEqual(marker["before_archive_sha256"], before)
        self.assertEqual(digest(self.store.path), marker["archive_sha256"] if committed else before)

        self.run_sync(resume=run_id, max_entries=1)
        recovered = load_json(path)
        self.assertNotIn("pending_import", recovered)
        self.assertEqual(recovered.get("curation_entry_ids", []), ["100"] if committed else [])
        self.assertEqual(recovered.get("new_asset_ids", []), marker["new_asset_ids"] if committed else [])

    def test_archive_commit_receipt_recovers_if_interrupted_after_replace(self):
        self.verify_import_interruption(committed=True)

    def test_archive_commit_receipt_is_discarded_if_interrupted_before_replace(self):
        self.verify_import_interruption(committed=False)

    def test_browser_subprocesses_respect_sync_deadline(self):
        client = ChromeDevTools(["synthetic-cli"])
        client.deadline = 101.0
        with (
            patch("knowledge_archive.adapters.x.capture.time.monotonic", return_value=100.5),
            patch("knowledge_archive.adapters.x.capture.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as process,
        ):
            client.call("list_pages")
        self.assertEqual(process.call_args.kwargs["timeout"], 0.5)
        with patch("knowledge_archive.adapters.x.capture.time.monotonic", return_value=101.0):
            with self.assertRaises(subprocess.TimeoutExpired):
                client.call("list_pages")

    def test_bounded_runs_do_not_starve_later_history(self):
        first = self.run_sync(max_entries=1)
        second = self.run_sync(max_entries=1)
        self.assertEqual([r[0] for r in self.seen], ["100", "101"])
        self.assertEqual(first["stop_reason"], "entry_budget")
        self.assertEqual(second["pending_counts"]["need_capture"], 3)
        self.assertEqual(second["needs_curation"], [])
        self.assertFalse((self.root / "view").exists())

    def test_resume_retains_completed_work_and_skips_repeated_scans(self):
        first = self.run_sync(max_entries=1)
        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover",
                side_effect=AssertionError("must reuse scan"),
            ),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=self.capture,
            ),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            second = sync(self.store, object(), max_entries=1, resume=first["run_id"])
        self.assertEqual([r[0] for r in self.seen], ["100", "101"])
        self.assertEqual(second["processed_total"], 2)

    def test_interruption_preserves_capture_for_resume(self):
        def interrupt(*args, **kwargs):
            self.capture(*args, **kwargs)
            raise KeyboardInterrupt()

        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery
            ),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=interrupt,
            ),
        ):
            with self.assertRaises(KeyboardInterrupt):
                sync(self.store, object(), max_entries=1)
        run_id = next(
            p.name for p in (self.root / ".archive/sync").iterdir() if p.is_dir()
        )
        self.run_sync(max_entries=1, resume=run_id)
        self.assertEqual(self.seen[-1], ("100", True))
        # Interrupted item remains queued and its evidence is resumed on retry.
        self.run_sync(max_entries=3)
        self.assertIn(("100", True), self.seen)

    def test_resume_advances_partial_threads_without_repeating_in_same_call(self):
        first = self.run_sync(max_entries=3)
        second = self.run_sync(max_entries=3, resume=first["run_id"])
        self.assertEqual(self.seen[3:], [("100", True), ("101", True), ("102", True)])
        self.assertEqual(second["processed_total"], 3)

    def test_ingest_gap_with_empty_browser_queue_pauses_and_keeps_both_collections(self):
        obs = observation(ids=("100",), target="100")
        obs["records"] = [source(article={"title": "Preview"})]
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example",
            "pending": {"100": ["reposts", "likes"]}, "attempts": {},
        })
        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.sync.ingest", wraps=ingest) as import_capture,
        ):
            first = sync(self.store, Browser([obs] * 3), max_entries=1)
        import_capture.assert_called_once()
        attempt = load_json(state_path)["attempts"]["100"]
        report = load_json(self.root / attempt["capture"] / "report.json")
        self.assertEqual(report["status"], "observed")
        self.assertEqual(report["pending_page_ids"], [])
        self.assertEqual(attempt["status"], "partial")
        self.assertEqual(first["paused"][0]["failure_reason"], "100:missing_article_body")
        self.assertEqual(first["paused"][0]["failure_details"]["content"], ["100:missing_article_body"])
        entry = self.store.load()["entries"]["100"]
        self.assertEqual(entry["capture_state"], "partial")
        self.assertEqual(entry["collections"], ["likes", "reposts"])
        self.run_sync()
        self.assertNotIn(("100", True), self.seen)
        self.assertEqual(load_json(state_path)["attempts"]["100"], attempt)

    def test_browser_outage_replays_only_offline_ready_checkpoints(self):
        attempts = {}
        for tid, scrolls in (("101", 0), ("102", 2)):
            obs = observation(ids=(tid,), target=tid)
            obs["records"] = [{**source(), "id": tid}]
            directory = self.store.runtime / "sync" / ("previous-" + tid)
            capture_thread(Browser([obs] * 3), tid, directory, 1, scrolls)
            # Old queue snapshots in both directions must be recomputed.
            checkpoint_path = directory / "checkpoint.json"
            checkpoint = load_json(checkpoint_path)
            checkpoint["queue"] = [tid] if scrolls else []
            atomic_json(checkpoint_path, checkpoint)
            attempts[tid] = {
                "count": 1, "status": "partial", "consecutive_failures": 1,
                "capture": str(directory.relative_to(self.store.root)),
            }
        state_path = self.root / "raw/sync-state.json"
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example", "attempts": attempts,
            "pending": {"100": ["reposts"], "102": ["likes", "reposts"]},
        })
        response = [{"type": "text", "text": "Could not connect to Chrome."}]
        cli = ChromeDevTools(["synthetic-cli"])
        with patch("knowledge_archive.adapters.x.capture.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0, json.dumps(response), "")):
            report = sync(self.store, cli)
        self.assertEqual(cli.calls, 1)
        self.assertEqual(report["stop_reason"], "browser_unavailable")
        self.assertEqual(list(report["discoveries"]), ["likes"])
        self.assertIn("Could not connect to Chrome", report["failures"][0]["error"])
        self.assertEqual(report["processed_this_invocation"], 1)
        state = load_json(state_path)
        self.assertNotIn("100", state["attempts"])
        self.assertEqual(state["attempts"]["101"], attempts["101"])
        self.assertEqual(state["attempts"]["102"]["status"], "observed")
        self.assertEqual(state["pending"], {"100": ["reposts"]})
        self.assertEqual(self.store.load()["entries"]["102"]["collections"], ["likes", "reposts"])

    def test_browser_disconnect_during_capture_is_a_run_failure(self):
        response = [{"type": "text", "text": "Could not connect to Chrome."}]
        cli = ChromeDevTools(["synthetic-cli"])
        state_path = self.root / "raw/sync-state.json"
        prior = {"count": 2, "status": "failed", "consecutive_failures": 2}
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example",
            "attempts": {"100": prior}, "pending": {"100": ["likes"]},
        })
        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.capture.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 0, '{"pages":[]}', ""),
                subprocess.CompletedProcess([], 0, json.dumps(response), ""),
            ]),
        ):
            report = sync(self.store, cli)
        self.assertEqual(report["stop_reason"], "browser_unavailable")
        self.assertEqual(len(report["failures"]), 1)
        self.assertNotIn("id", report["failures"][0])
        self.assertEqual(report["processed_this_invocation"], 0)
        self.assertEqual(load_json(state_path)["attempts"], {"100": prior})
        self.assertEqual(cli.calls, 2)

    def test_capture_outage_tracks_new_evidence_after_replacing_unusable_checkpoint(self):
        state_path = self.root / "raw/sync-state.json"
        old = ".archive/sync/previous-100"
        (self.root / old).mkdir(parents=True)
        original = {"count": 2, "status": "partial", "consecutive_failures": 2, "capture": old}
        atomic_json(state_path, {
            "schema_version": 1, "profile": "example",
            "attempts": {"100": original}, "pending": {},
        })
        data = self.store.load()
        for tid in ("101", "102"):
            data["entries"][tid]["capture_state"] = "observed"
        self.store.save(data)
        obs = observation(ids=("100",), target="100")
        obs["records"] = [source()]
        browser = Browser([obs, BrowserUnavailable("Chrome disconnected")])
        with patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery):
            summary = sync(self.store, browser)
        after = load_json(state_path)["attempts"]["100"]
        self.assertNotEqual(after["capture"], old)
        self.assertEqual(after, {**original, "capture": after["capture"]})
        checkpoint = load_json(self.root / after["capture"] / "checkpoint.json")
        self.assertEqual(len(checkpoint["accepted"]), 1)
        self.assertEqual(summary["processed_this_invocation"], 0)

    def test_confirmed_disconnect_excuses_only_transport_failures(self):
        data = self.store.load()
        for tid in ("101", "102"):
            data["entries"][tid]["capture_state"] = "observed"
        self.store.save(data)
        state_path = self.root / "raw/sync-state.json"
        original = {"count": 2, "status": "partial", "consecutive_failures": 2}
        for error, charge in (
            (subprocess.TimeoutExpired("evaluate_script", 45), False),
            (ConnectionResetError("Browser socket closed"), False),
            (ValueError("Invalid page data"), True),
            (CaptureError("Selected post was not observed"), True),
        ):
            with self.subTest(error=type(error).__name__):
                atomic_json(state_path, {
                    "schema_version": 1, "profile": "example",
                    "attempts": {"100": original}, "pending": {"100": ["likes"]},
                })
                browser = Browser([error])
                with (
                    patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
                    patch.object(browser, "owns_page", side_effect=BrowserUnavailable("Chrome disconnected")),
                ):
                    summary = sync(self.store, browser)
                state = load_json(state_path)
                self.assertEqual(summary["stop_reason"], "browser_unavailable")
                self.assertEqual(state["pending"], {"100": ["likes"]})
                if charge:
                    self.assertEqual(summary["processed_this_invocation"], 1)
                    self.assertEqual(summary["paused"][0]["failure_reason"], str(error))
                    self.assertEqual(state["attempts"]["100"]["consecutive_failures"], 3)
                else:
                    self.assertEqual(summary["processed_this_invocation"], 0)
                    self.assertEqual(summary["paused"], [])
                    self.assertEqual(state["attempts"]["100"], original)
                    self.assertEqual(summary["failures"], [{"error": "Chrome disconnected"}])

    def test_completed_capture_is_ingested_when_cleanup_loses_browser(self):
        obs = observation(ids=("100",), target="100")
        obs["records"] = [source()]
        browser = Browser([obs] * 3)
        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch.object(browser, "owns_page", side_effect=BrowserUnavailable("Chrome disconnected")),
        ):
            summary = sync(self.store, browser)
        state = load_json(self.root / "raw/sync-state.json")
        self.assertEqual(summary["stop_reason"], "browser_unavailable")
        self.assertEqual(summary["failures"], [{"error": "Chrome disconnected"}])
        self.assertEqual(summary["paused"], [])
        self.assertEqual(summary["processed_this_invocation"], 1)
        self.assertEqual(set(state["attempts"]), {"100"})
        attempt = state["attempts"]["100"]
        self.assertEqual(attempt["status"], "observed")
        self.assertEqual(self.store.load()["entries"]["100"]["capture_state"], "observed")
        saved = load_json(self.root / attempt["capture"] / "report.json")
        self.assertEqual(saved["failures"][0]["reason"], "tab_cleanup_failed")

    def test_discovery_cleanup_outage_keeps_verified_overlap_and_stops_browser(self):
        from test_discover import Browser as CollectionBrowser, observation as collection_observation

        data = self.store.load()
        for index in range(103, 121):
            tid = str(index)
            data["records"]["x:" + tid] = {**data["records"]["x:100"], "source_id": tid}
            data["entries"][tid] = {**data["entries"]["100"], "record_id": "x:" + tid, "members": ["x:" + tid]}
        self.store.save(data)
        browser = CollectionBrowser([collection_observation(list(data["entries"]))])
        with patch.object(browser, "owns_page", side_effect=BrowserUnavailable("Chrome disconnected")):
            summary = sync(self.store, browser)
        scan = summary["discoveries"]["likes"]
        self.assertEqual(scan["status"], "observed")
        self.assertEqual(scan["stop_reason"], "known_overlap")
        self.assertEqual(summary["stop_reason"], "browser_unavailable")
        self.assertEqual(summary["processed_this_invocation"], 0)
        saved = load_json(self.root / scan["path"] / "report.json")
        self.assertIn("tab_cleanup_failed", saved["failures"][0])
        self.assertFalse(load_json(self.root / "raw/sync-state.json")["scans"])

    def test_login_failure_stops_before_capture(self):
        def failed(*args, **kwargs):
            return {"ids": [], "status": "failed", "stop_reason": "login_required"}

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=failed),
            patch("knowledge_archive.adapters.x.sync.capture_thread") as capture,
        ):
            report = sync(self.store, object())
        capture.assert_not_called()
        self.assertEqual(report["stop_reason"], "login_required")
        self.assertEqual(report["status"], "partial")

    def test_one_unresolved_collection_does_not_block_known_history(self):
        def discovery(client, profile, collection, *args, **kwargs):
            if collection == "reposts":
                return {
                    "ids": [],
                    "status": "failed",
                    "stop_reason": "unresolved",
                    "failures": ["unsupported_list_structure"],
                }
            return {"ids": [], "status": "observed", "stop_reason": "known_overlap"}

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=discovery),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=self.capture,
            ),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            report = sync(self.store, object(), max_entries=1)
        self.assertEqual(self.seen, [("100", False)])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["discoveries"]["reposts"]["status"], "failed")
        self.assertEqual(
            report["failures"],
            [
                {
                    "collection": "reposts",
                    "error": "unresolved",
                    "details": ["unsupported_list_structure"],
                }
            ],
        )

    def test_identity_failures_stop_all_account_work(self):
        for reason in ("wrong_account", "wrong_route"):
            with (
                self.subTest(reason=reason),
                patch(
                    "knowledge_archive.adapters.x.sync.discover",
                    return_value={"ids": [], "status": "failed", "stop_reason": reason},
                ),
                patch("knowledge_archive.adapters.x.sync.capture_thread") as capture,
            ):
                report = sync(self.store, object())
                capture.assert_not_called()
                self.assertEqual(report["stop_reason"], reason)
                self.assertEqual(report["failures"][0]["error"], reason)

    def test_observed_pending_is_reconciled_without_recapture_or_resetting_progress(
        self,
    ):
        data = self.store.load()
        for entry in data["entries"].values():
            entry.update(capture_state="observed", collections=["likes", "reposts"])
        self.store.save(data)
        # A disabled collection's already satisfied request can also be removed.
        (self.root / "archive.toml").write_text(
            '[sources.x]\nprofile="example"\ncollections=["likes"]\n'
        )
        state = {
            "schema_version": 1,
            "profile": "example",
            "pending": {tid: ["reposts"] for tid in data["entries"]},
            "attempts": {"100": {"count": 4, "status": "observed", "at": "old"}},
            "scans": {
                "likes": {"known_ids": ["old"], "depth": 17},
                "reposts": {"known_ids": ["older"], "depth": 19},
            },
        }
        atomic_json(self.root / "raw/sync-state.json", state)
        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover",
                return_value={
                    "ids": [],
                    "status": "partial",
                    "stop_reason": "scroll_budget",
                },
            ),
            patch("knowledge_archive.adapters.x.sync.capture_thread") as capture,
        ):
            report = sync(self.store, object())
        capture.assert_not_called()
        after = load_json(self.root / "raw/sync-state.json")
        self.assertEqual(after["pending"], {})
        self.assertEqual(after["attempts"], state["attempts"])
        self.assertEqual(after["scans"], state["scans"])
        self.assertEqual(self.store.load(), data)
        self.assertEqual(report["reconciled_requests"], 3)
        self.assertEqual(report["processed_this_invocation"], 0)
        self.assertEqual(report["pending_discovered"], 0)

    def test_reconciliation_keeps_missing_collection_partial_and_absent_sources(self):
        data = self.store.load()
        data["entries"]["100"]["capture_state"] = "observed"
        data["entries"]["101"]["capture_state"] = "partial"
        data["entries"]["102"]["capture_state"] = "observed"
        # Same source_id on a non-X record must not satisfy an X request.
        data["records"]["demo:102"] = data["records"].pop("x:102")
        data["records"]["demo:102"]["source"] = "demo"
        data["entries"]["102"].update(record_id="demo:102", members=["demo:102"])
        self.store.save(data)
        requested = {
            "100": ["likes", "reposts"],
            "101": ["likes", "reposts"],
            "102": ["likes"],
            "999": ["reposts"],
        }
        atomic_json(
            self.root / "raw/sync-state.json",
            {
                "schema_version": 1,
                "profile": "example",
                "pending": requested,
                "attempts": {},
            },
        )
        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery
            ),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=RuntimeError("offline"),
            ),
        ):
            report = sync(self.store, object())
        self.assertEqual(
            load_json(self.root / "raw/sync-state.json")["pending"],
            {
                "100": ["reposts"],
                "101": ["likes", "reposts"],
                "102": ["likes"],
                "999": ["reposts"],
            },
        )
        self.assertEqual(report["reconciled_requests"], 1)
        self.assertEqual(report["pending_discovered"], 4)
        self.assertEqual(self.store.load(), data)

    def test_processing_enabled_collection_retains_unfulfilled_disabled_request(self):
        (self.root / "archive.toml").write_text(
            '[sources.x]\nprofile="example"\ncollections=["likes"]\n'
        )
        atomic_json(
            self.root / "raw/sync-state.json",
            {
                "schema_version": 1,
                "profile": "example",
                "pending": {"100": ["likes", "reposts"]},
                "attempts": {},
            },
        )
        self.run_sync(max_entries=1)
        self.assertEqual(
            load_json(self.root / "raw/sync-state.json")["pending"],
            {"100": ["reposts"]},
        )
        self.assertNotIn("reposts", self.store.load()["entries"]["100"]["collections"])

    def test_pending_collection_membership_survives_budget_and_failure(self):
        def discovered(client, profile, collection, *args, **kwargs):
            return {
                "ids": ["100"] if collection == "reposts" else [],
                "status": "observed",
                "stop_reason": "known_overlap",
            }

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=discovered),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=RuntimeError("transport unavailable"),
            ),
        ):
            report = sync(self.store, object(), max_entries=1)
        self.assertEqual(report["pending_discovered"], 1)
        self.assertEqual(len(report["failures"]), 1)
        self.run_sync(max_entries=3, resume=report["run_id"])
        self.assertIn("reposts", self.store.load()["entries"]["100"]["collections"])
        self.assertEqual(load_json(self.root / "raw/sync-state.json")["pending"], {})

    def test_partial_scan_preserves_old_baseline_across_runs_and_resume(self):
        calls = []

        def discovery(client, profile, collection, output, known, **kwargs):
            if collection == "reposts":
                calls.append((set(known), kwargs["max_scrolls"]))
                return {
                    "ids": ["100"],
                    "status": "partial",
                    "stop_reason": "scroll_budget",
                    "observation_files": ["a", "b", "c"],
                }
            return {"ids": [], "status": "observed", "stop_reason": "known_overlap"}

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=discovery),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=self.capture,
            ),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            first = sync(self.store, object(), max_entries=1, scan_scrolls=2)
            self.assertIn("reposts", self.store.load()["entries"]["100"]["collections"])
            sync(self.store, object(), max_entries=1, scan_scrolls=2)
            sync(
                self.store,
                object(),
                max_entries=1,
                scan_scrolls=4,
                resume=first["run_id"],
            )
        self.assertEqual(calls, [(set(), 2), (set(), 4), (set(), 6)])

    def test_failed_capture_can_retry_same_run_after_login(self):
        def failed(*args, **kwargs):
            self.capture(*args, **kwargs)
            return {"status": "failed", "error": "login_required", "visits": []}

        with (
            patch(
                "knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery
            ),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread", side_effect=failed
            ),
        ):
            first = sync(self.store, object(), max_entries=1)
        self.assertEqual(first["processed_total"], 0)
        second = self.run_sync(max_entries=1, resume=first["run_id"])
        self.assertEqual(second["processed_total"], 1)
        # Historical login failure is preserved on disk but no longer active.
        self.assertFalse(second["failures"])

    def test_parallel_sync_rejected_before_browser_access(self):
        path = self.root / ".archive/sync"
        path.mkdir(parents=True)
        with (path / "writer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "Another account sync"):
                self.run_sync()

    def test_temporary_failure_retries_next_run_and_pauses_after_three(self):
        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")),
        ):
            for count in range(1, 4):
                report = sync(self.store, object(), max_entries=3)
                self.assertEqual(report["processed_this_invocation"], 3)
                attempt = load_json(self.root / "raw/sync-state.json")["attempts"]["100"]
                self.assertEqual(attempt["consecutive_failures"], count)
                self.assertEqual(attempt["paused"], count == 3)
            skipped = sync(self.store, object())
        self.assertEqual(skipped["processed_this_invocation"], 0)
        self.assertEqual(len(skipped["paused"]), 3)
        resumed = self.run_sync(resume=report["run_id"], max_entries=3)
        self.assertEqual(resumed["processed_this_invocation"], 3)
        self.assertEqual(resumed["paused"], [])

    def test_budget_partial_remains_pending_and_pauses_after_three(self):
        def bounded(*args, **kwargs):
            report = self.capture(*args, **kwargs)
            report["visits"] = [{"stop_reason": "total_scroll_budget"}]
            return report

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=bounded),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            for _ in range(3):
                report = sync(self.store, object(), max_entries=3)
            skipped = sync(self.store, object())
        self.assertEqual(report["pending_counts"]["need_capture"], 3)
        self.assertEqual(len(report["paused"]), 3)
        self.assertEqual(report["paused"][0]["failure_reason"], "total_scroll_budget")
        self.assertEqual(skipped["processed_this_invocation"], 0)
        state = load_json(self.root / "raw/sync-state.json")
        self.assertTrue((self.root / state["attempts"]["100"]["capture"] / "checkpoint.json").is_file())

    def test_real_capture_parse_failure_pauses_immediately(self):
        error = json.JSONDecodeError("invalid browser payload", "{", 1)
        with patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery):
            report = sync(self.store, Browser([error]), max_entries=1)
        self.assertEqual(report["paused"][0]["id"], "100")
        self.assertEqual(report["paused"][0]["failure_reason"], str(error))
        attempt = load_json(self.root / "raw/sync-state.json")["attempts"]["100"]
        capture_report = load_json(self.root / attempt["capture"] / "report.json")
        self.assertTrue(capture_report["parse_error"])
        self.assertEqual(capture_report["status"], "failed")

    def test_progress_recompute_failure_pauses_immediately(self):
        from knowledge_archive.adapters.x.sync import _failure_state

        details = [{"reason": "progress_recompute_failed", "detail": "invalid evidence"}]
        attempt = _failure_state({"status": "failed", "failures": details}, {})
        self.assertTrue(attempt["paused"])
        self.assertEqual(attempt["failure_reason"], "progress_recompute_failed")
        self.assertEqual(attempt["failure_details"], details)

    def test_capture_parse_exceptions_pause_but_transport_errors_retry(self):
        for error, paused in (
            (json.JSONDecodeError("invalid capture", "{", 1), True),
            (ValueError("invalid field"), True),
            (KeyError("missing field"), True),
            (TypeError("invalid payload"), True),
            (OSError("offline"), False),
            (subprocess.TimeoutExpired("capture", 1), False),
        ):
            with self.subTest(error=type(error).__name__):
                atomic_json(self.root / "raw/sync-state.json", {
                    "schema_version": 1, "profile": "example",
                    "pending": {}, "attempts": {},
                })
                with (
                    patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
                    patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=error),
                ):
                    report = sync(self.store, object(), max_entries=3)
                    attempt = load_json(self.root / "raw/sync-state.json")["attempts"]["100"]
                    self.assertEqual(attempt["paused"], paused)
                    self.assertEqual(attempt["failure_reason"], str(error))
                    self.assertEqual(attempt["consecutive_failures"], 1)
                    self.assertEqual(len(report["paused"]), 3 if paused else 0)
                    next_report = sync(self.store, object(), max_entries=3)
                self.assertEqual(next_report["processed_this_invocation"], 0 if paused else 3)

    def test_extraction_pauses_immediately_and_resume_is_scoped(self):
        def broken(*args, **kwargs):
            report = self.capture(*args, **kwargs)
            report["extraction_issues"] = [{"record_id": "100", "reason": "missing_text"}]
            return report

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=broken),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            first = sync(self.store, object(), max_entries=1)
            second = sync(self.store, object(), max_entries=1)
            third = sync(self.store, object(), max_entries=1)
        self.assertEqual(len(third["paused"]), 3)
        self.assertEqual(first["paused"][0]["failure_reason"], "extraction_issues")
        self.assertEqual(self.run_sync()["processed_this_invocation"], 0)
        resumed = self.run_sync(resume=second["run_id"])
        self.assertEqual(resumed["processed_this_invocation"], 1)
        self.assertEqual(self.seen[-1], ("101", True))
        self.assertEqual({p["id"] for p in resumed["paused"]}, {"100", "102"})

    def test_observed_resets_failures_and_changing_errors_still_count(self):
        from knowledge_archive.adapters.x.sync import _failure_state

        previous = {}
        for i in range(3):
            previous = _failure_state({"status": "failed", "error": str(i)}, previous)
        self.assertTrue(previous["paused"])
        self.assertEqual(_failure_state({"status": "observed"}, previous), {})
        self.assertEqual(_failure_state({"status": "failed", "error": "login_required"}, {})["paused"], True)

    def test_old_calendar_fields_do_not_block_retry(self):
        atomic_json(self.root / "raw/sync-state.json", {
            "schema_version": 1, "profile": "example", "pending": {},
            "attempts": {"100": {"count": 1, "status": "failed", "at": "old",
                                  "next_retry_at": "2099-01-01T00:00:00Z",
                                  "extractor_revision": "old"}},
        })
        self.run_sync(max_entries=3)
        self.assertIn(("100", False), self.seen)
        attempt = load_json(self.root / "raw/sync-state.json")["attempts"]["100"]
        self.assertNotIn("next_retry_at", attempt)
        self.assertNotIn("extractor_revision", attempt)

    def test_new_discovery_precedes_active_and_resume_failures(self):
        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=self.discovery),
            patch("knowledge_archive.adapters.x.sync.capture_thread", side_effect=RuntimeError("offline")),
        ):
            first = sync(self.store, object(), max_entries=1)
        run_path = self.root / first["report"]
        run = load_json(run_path)
        run["active"] = "100"
        atomic_json(run_path, run)
        state_path = self.root / "raw/sync-state.json"
        state = load_json(state_path)
        state["pending"]["102"] = ["likes"]
        atomic_json(state_path, state)
        self.run_sync(max_entries=1, resume=first["run_id"])
        self.assertEqual(self.seen, [("102", False)])

    def test_deleted_source_is_suppressed_without_replacing_scan_baseline(self):
        data = self.store.load()
        del data["entries"]["100"]
        data["deleted_entries"] = {"100": {
            "source": "x", "source_id": "100", "record_id": "x:100",
            "reason": "user removed", "deleted_at": "2026-01-01T00:00:00Z",
        }}
        self.store.save(data)
        attempts = {"100": {"count": 2, "at": "2026-01-01T00:00:00Z", "status": "failed"}}
        atomic_json(self.root / "raw/sync-state.json", {
            "schema_version": 1, "profile": "example", "pending": {"100": ["likes"]},
            "attempts": attempts, "scans": {"likes": {"known_ids": ["old"], "depth": 4}},
        })
        anchors = {}

        def discovery(client, profile, collection, output, known, **kwargs):
            anchors[collection] = known
            if collection == "likes":
                # The deleted item was imported from the incomplete scan's
                # prefix. Treating it as a new anchor would hide the old tail.
                if "100" in known:
                    return {"ids": ["100"], "status": "observed", "stop_reason": "known_overlap"}
                return {"ids": ["100", "999"], "status": "partial", "stop_reason": "scroll_budget"}
            return {"ids": ["100"], "status": "partial", "stop_reason": "scroll_budget"}

        self.discovery = discovery
        self.run_sync(max_entries=3)
        state = load_json(self.root / "raw/sync-state.json")
        self.assertEqual(anchors["likes"], {"old"})
        self.assertEqual(anchors["reposts"], {"100"})
        self.assertEqual(state["scans"]["likes"], {"known_ids": ["old"], "depth": 4})
        self.assertEqual(state["attempts"]["100"], attempts["100"])
        self.assertNotIn("100", state["pending"])
        self.assertEqual(state["pending"]["999"], ["likes"])
        self.assertNotIn("100", [tid for tid, _ in self.seen])

    def test_old_attempt_without_report_remains_retryable(self):
        atomic_json(self.root / "raw/sync-state.json", {
            "schema_version": 1, "profile": "example", "pending": {},
            "attempts": {"100": {"count": 4, "at": "2026-01-01T00:00:00Z", "status": "failed"}},
        })
        self.run_sync(max_entries=3)
        self.assertIn(("100", False), self.seen)

    def test_legacy_runtime_state_migrates_without_losing_partial_scan_anchor(self):
        legacy = self.root / ".archive/sync/state.json"
        atomic_json(
            legacy,
            {
                "schema_version": 1,
                "profile": "example",
                "pending": {},
                "attempts": {},
                "scans": {"likes": {"known_ids": ["old"], "depth": 4}},
            },
        )
        baselines = []

        def discovery(client, profile, collection, output, known, **kwargs):
            if collection == "likes":
                baselines.append((known, kwargs["max_scrolls"]))
            return {
                "ids": [],
                "status": "partial",
                "stop_reason": "scroll_budget",
                "observation_files": [],
            }

        with (
            patch("knowledge_archive.adapters.x.sync.discover", side_effect=discovery),
            patch(
                "knowledge_archive.adapters.x.sync.capture_thread",
                side_effect=self.capture,
            ),
            patch("knowledge_archive.adapters.x.sync.ingest", side_effect=self.ingest),
        ):
            sync(self.store, object(), max_entries=1, scan_scrolls=2)
        self.assertEqual(baselines, [({"old"}, 6)])
        self.assertTrue((self.root / "raw/sync-state.json").is_file())
        self.assertEqual(load_json(legacy)["scans"]["likes"]["depth"], 4)

    def test_invalid_config_and_resume_path_rejected(self):
        with self.assertRaisesRegex(ValueError, "Resume requires"):
            self.run_sync(resume="../escape")
        (self.root / "archive.toml").write_text(
            '[sources.x]\nprofile="../escape"\ncollections=["likes"]'
        )
        with self.assertRaisesRegex(ValueError, "profile"):
            self.run_sync()


if __name__ == "__main__":
    unittest.main()
