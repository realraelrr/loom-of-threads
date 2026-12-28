"""Bounded account discovery and thread capture; semantic curation stays with Agent."""

from contextlib import ExitStack
import fcntl
import re
import subprocess
import time
import uuid
from urllib.parse import urlsplit

from .capture import CaptureError, ChromeDevTools, capture_thread
from .discover import OVERLAP, discover
from .ingest import ingest
from ...core.model import pending, validate, timestamp
from ...core.store import atomic_json, digest, load_json, utcnow


def _failure_state(report, previous, result=None):
    state = result["capture_state"] if result else report["status"]
    if state == "observed":
        return {}
    failures = report.get("failures", [])
    if report.get("browser_error"):
        failures = [item for item in failures if item.get("reason") != "tab_cleanup_failed"]
    visits = report.get("visits", [])
    reasons = [f.get("reason") for f in failures]
    reasons.extend(v["stop_reason"] for v in visits if v.get("stop_reason") not in (
        None, "no_new_visible_nodes", "direct_reference_observed", "context_observed",
    ))
    error = report.get("error", "")
    issues = report.get("extraction_issues", [])
    gaps = {k: v for k, v in (result or {}).get("capture_issues", {}).items() if v}
    exhausted = result is not None and (
        report["status"] == "observed" or report.get("pending_page_ids") == []
    )
    login = "login" in error.lower() or "login_required" in reasons
    unavailable = any(f.get("state") == "unavailable" for f in failures)
    if unavailable:
        reason = "source_unavailable"
    elif login:
        reason = "login_required"
    elif issues:
        reason = "extraction_issues"
    elif gaps.get("content"):
        reason = gaps["content"][0]
    else:
        reason = error or next((r for r in reasons if r), None) or next(iter(gaps), "incomplete_capture")
    consecutive = previous.get("consecutive_failures", 0) + 1
    return {
        "failure_reason": reason,
        "failure_details": issues or failures or gaps or visits,
        "consecutive_failures": consecutive,
        "paused": bool(
            unavailable or login or issues or exhausted or report.get("parse_error")
            or "progress_recompute_failed" in reasons or consecutive >= 3
        ),
    }


def _capture_entry(
    store, client, tid, directory, collections, previous, *, before_commit, **capture_options,
):
    """Run one capture and determine its outcome from the committed entry."""
    result = None
    report = {}
    try:
        report = capture_thread(client, tid, directory, **capture_options)
        if report is None or report.get("stop_reason") == "browser_unavailable":
            return report, None, None
        if report["status"] in ("observed", "partial"):
            def mark(imported, before, after):
                outcome = {"status": imported["capture_state"], **_failure_state(report, previous, imported)}
                before_commit(imported, before, after, outcome)

            result = ingest(store, directory, collections, before_commit=mark)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        report = {
            **report,
            "status": "failed",
            "error": str(error),
            "parse_error": isinstance(error, (ValueError, KeyError, TypeError)),
        }
    status = result["capture_state"] if result is not None else report["status"]
    return report, {"status": status, **_failure_state(report, previous, result)}, result


def sync(
    store,
    client,
    *,
    max_entries=20,
    max_seconds=900,
    max_pages=8,
    max_scrolls=6,
    scan_scrolls=30,
    max_total_scrolls=80,
    resume=None,
    run_id=None,
    recent_only=False,
):
    started = time.monotonic()
    if (
        min(max_entries, max_seconds, max_pages, max_total_scrolls) < 1
        or min(max_scrolls, scan_scrolls) < 0
    ):
        raise ValueError("Sync budgets must be positive; scroll budgets may be zero")
    if run_id is not None and (
        resume is not None or not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id)
    ):
        raise ValueError("Run ID must be 32 lowercase hexadecimal digits and cannot be used with resume")
    source = store.config().get("sources", {}).get("x", {})
    profile, collections = source.get("profile"), source.get("collections")
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", profile):
        raise ValueError("Configure sources.x.profile with an X handle")
    if (
        not isinstance(collections, list)
        or not collections
        or len(set(collections)) != len(collections)
        or any(c not in ("likes", "reposts") for c in collections)
    ):
        raise ValueError("Configure unique supported sources.x.collections")
    data = store.load()
    validate(data, store)
    runtime = store.runtime / "sync"
    runtime.mkdir(parents=True, exist_ok=True)
    if not runtime.resolve().is_relative_to(store.root):
        raise ValueError("Sync runtime escapes archive root")
    with (runtime / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another account sync is running") from None
        deadline = None
        if isinstance(client, ChromeDevTools):
            original_profile, client.profile = client.profile, profile
            deadline = client.deadline
            client.deadline = started + max_seconds
        try:
            return _run(
                store,
                client,
                runtime,
                profile,
                collections,
                max_entries,
                max_seconds,
                max_pages,
                max_scrolls,
                scan_scrolls,
                max_total_scrolls,
                resume,
                run_id,
                started,
                recent_only,
            )
        finally:
            if isinstance(client, ChromeDevTools):
                client.profile = original_profile
                client.deadline = deadline
            fcntl.flock(lock, fcntl.LOCK_UN)


def _capture_candidates(data, state, collections):
    reconciled_requests = 0
    deleted = {
        e["source_id"] for e in data.get("deleted_entries", {}).values()
        if e["source"] == "x"
    }
    completed = {}
    for entry in data["entries"].values():
        record = data["records"][entry["record_id"]]
        if record["source"] == "x" and entry["capture_state"] == "observed":
            completed.setdefault(record["source_id"], set()).update(
                entry["collections"]
            )
    # Manual imports/backfill may finish a queued discovery after it was
    # saved. Reconcile each collection against current source truth before
    # spending capture budget; scan anchors and attempt history are separate.
    for tid, requested in list(state["pending"].items()):
        remaining = [c for c in requested
                     if tid not in deleted and c not in completed.get(tid, set())]
        reconciled_requests += len(requested) - len(remaining)
        if remaining:
            state["pending"][tid] = remaining
        else:
            del state["pending"][tid]
    candidates = {
        tid: [c for c in cols if c in collections]
        for tid, cols in state["pending"].items()
        if any(c in collections for c in cols)
    }
    for entry in data["entries"].values():
        record = data["records"][entry["record_id"]]
        if (record["source"] == "x" and entry["capture_state"] != "observed"
                and record["source_id"] not in deleted):
            cols = [c for c in entry["collections"] if c in collections or c == "manual"]
            if cols:
                candidates[record["source_id"]] = list(
                    dict.fromkeys(
                        [*candidates.get(record["source_id"], []), *cols]
                    )
                )
    return candidates, reconciled_requests


def _link_collections(store, discoveries):
    """A verified list is sufficient proof of a second collection, never of content."""
    links = {}
    for collection, result in discoveries.items():
        if result.get("recent_reliable"):
            for tid in result.get("recent_ids", []):
                links.setdefault(tid, {})[collection] = result["path"]
    if not links:
        return []
    updated = []
    with store.writer():
        data, expected = store.snapshot()
        for entry in data["entries"].values():
            record = data["records"][entry["record_id"]]
            if record["source"] != "x" or entry["capture_state"] != "observed":
                continue
            for collection, path in links.get(record["source_id"], {}).items():
                if collection not in entry["collections"]:
                    entry["collections"].append(collection)
                    entry.setdefault("collection_evidence", {})[collection] = path
                    updated.append(record["source_id"])
        if updated:
            validate(data, store)
            store.save(data, expected)
    return updated


def _archived_recent_ids(store, profile, collection, reachable, scan_scrolls):
    """Initialize the head baseline using accepted account-list evidence."""
    if not reachable:
        return set()
    root = store.root / "raw/evidence/discovery"
    if not root.resolve().is_relative_to(store.root):
        raise ValueError("Discovery evidence path escapes archive root")
    routes = {f"/{profile.lower()}/{collection}"}
    if collection == "likes":
        routes.add("/i/history/likes")
    fallback = set()
    paths = sorted(
        root.glob(f"*/{collection}-*/report.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in paths:
        if not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            report = load_json(path)
            if (
                report.get("schema_version") != 1
                or report["profile"].lower() != profile.lower()
                or report["collection"] != collection
                or report["status"] not in ("observed", "partial")
            ):
                continue
            accepted = set()
            for name in report["observation_files"][:max(30, scan_scrolls) + 1]:
                if not re.fullmatch(r"observation-[0-9]+\.json", name):
                    break
                observation = path.parent / name
                if (
                    not observation.resolve().is_relative_to(path.parent.resolve())
                    or digest(observation) != report["observation_hashes"][name]
                ):
                    break
                frame = load_json(observation)
                url = urlsplit(frame["page_url"])
                if (
                    frame.get("schema_version") != 1
                    or frame["profile"].lower() != profile.lower()
                    or frame["collection"] != collection
                    or frame["page_state"] != "content"
                    or frame["issues"]
                    or url.scheme != "https"
                    or url.netloc != "x.com"
                    or url.path.lower().rstrip("/") not in routes
                ):
                    break
                accepted.update(reachable.intersection(frame["selected_ids"], report["ids"]))
                if len(accepted) >= OVERLAP * 2:
                    return accepted
            if len(accepted) >= OVERLAP:
                return accepted
            if len(accepted) > len(fallback):
                fallback = accepted
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # An unusable legacy report cannot seed the baseline.
    return fallback


def _advance_discovery(scan, continue_history=None):
    try:
        return False, scan.send(continue_history)
    except StopIteration as finished:
        return True, finished.value


def _discover_collections(
    store, client, profile, collections, state, state_path, run,
    run_id, started, max_seconds, scan_scrolls, recent_only, checkpoint,
):
    def enqueue(collection, ids, known):
        for tid in ids:
            if not isinstance(tid, str) or not tid.isascii() or not tid.isdigit():
                raise ValueError("Discovery returned a non-decimal source ID")
            if tid not in known:
                state["pending"][tid] = list(
                    dict.fromkeys([*state["pending"].get(tid, []), collection])
                )
    def accept_head(collection, report, known, reachable, baseline, *, finished=False):
        head = report.get("recent_ids", [])
        recent = set(head)
        # In a head-only run every accepted frame is recent. An unreadable
        # neighbour invalidates overlap, never another row's explicit action.
        selected = (report["ids"] if recent_only and report["status"] in ("observed", "partial")
                    else head)
        new = set(selected) - reachable
        enqueue(collection, selected, known)
        fresh.update(set(selected) - known)
        if recent_only:
            for tid in set(selected) - known:
                state["attempts"].setdefault(tid, {})["recent"] = True
        # A clean, disconnected head can seed next round's comparison while
        # this round still reports the gap. The historical scan keeps its own
        # old anchors. Publish the queued relationships with the new baseline.
        connected = report.get("recent_observed")
        clean_end = (
            finished and not report.get("failures") and not report.get("browser_error")
            and report["stop_reason"] in (
                "known_overlap", "scroll_budget", "time_budget", "stalled_viewport", "history_deferred",
            )
        )
        if report.get("recent_reliable") and (not recent_only or not report.get("failures")) and (
            connected or (clean_end and (len(recent) >= OVERLAP or len(baseline) < OVERLAP))
        ):
            previous = sorted(baseline) if connected or len(baseline) < OVERLAP else []
            state["recent"][collection] = list(dict.fromkeys([*head, *previous]))[:2 * OVERLAP]
        atomic_json(state_path, state)
        return len(new)

    def accept(collection, report, known, reachable, baseline, scan, output):
        new_count = accept_head(collection, report, known, reachable, baseline, finished=True)
        if not recent_only:
            enqueue(collection, report["ids"], known)
            if report["status"] == "observed":
                scans.pop(collection)
            else:
                scan["depth"] = max(scan["depth"], len(report.get("observation_files", [])) - 1)
        atomic_json(state_path, state)
        result = {
            "status": report["status"],
            "stop_reason": report["stop_reason"],
            "count": len(report["ids"]),
            "path": str(output.relative_to(store.root)),
            "recent_observed": report.get("recent_observed", False),
            "recent_count": len(report.get("recent_ids", [])),
            "recent_reliable": report.get("recent_reliable", False),
            "new_count": new_count,
            "history_depth": scans.get(collection, {}).get("depth", 0),
            "history_deferred": recent_only,
            "recent_ids": report.get("recent_ids", []),
        }
        updates[collection] = run["discoveries"][collection] = result
        stop = None
        if report["status"] == "failed":
            run["failures"].append({
                "collection": collection,
                "error": report.get("error") or report["stop_reason"],
                "details": report.get("failures", []),
            })
            if report["stop_reason"] in (
                "login_required", "wrong_account", "wrong_route", "browser_unavailable",
            ):
                stop = report["stop_reason"]
        if report.get("browser_error") and stop != "browser_unavailable":
            run["failures"].append({"collection": collection, "error": report["browser_error"]})
            stop = stop or "browser_unavailable"
        checkpoint()
        return stop

    fresh, updates, waiting = set(), {}, []
    stopped = None
    scans = state.setdefault("scans", {})
    evidence = store.root / "raw/evidence/discovery" / run_id
    if not evidence.resolve().is_relative_to(store.root):
        raise ValueError("Discovery evidence path escapes archive root")
    evidence.mkdir(parents=True, exist_ok=True)
    with ExitStack() as opened:
        for collection in collections:
            saved = run["discoveries"].get(collection, {})
            if saved.get("status") == "observed" or (recent_only and saved.get("recent_observed")):
                continue
            remaining = int(max_seconds - (time.monotonic() - started))
            if remaining < 1:
                stopped = "time_budget"
                break
            data = store.load()
            known = {
                data["records"][e["record_id"]]["source_id"]
                for e in data["entries"].values()
                if collection in e["collections"]
                and data["records"][e["record_id"]]["source"] == "x"
            }
            deleted = {
                e["source_id"] for e in data.get("deleted_entries", {}).values()
                if e["source"] == "x"
            }
            known.update(deleted)
            reachable = known | {
                tid for tid, requested in state["pending"].items() if collection in requested
            }
            baselines = state.setdefault("recent", {})
            if collection not in baselines:
                baselines[collection] = sorted(
                    _archived_recent_ids(store, profile, collection, reachable, scan_scrolls)
                )
            baseline = set(baselines[collection]) & reachable
            scan = ({"known_ids": [], "depth": 0} if recent_only else
                    scans.setdefault(collection, {"known_ids": sorted(known), "depth": 0}))
            atomic_json(state_path, state)
            output = evidence / (collection + "-" + uuid.uuid4().hex)
            discovery = discover(
                client, profile, collection, output, set(scan["known_ids"]),
                max_scrolls=scan["depth"] + scan_scrolls,
                max_seconds=max(1, remaining // (len(collections) + 1)),
                recent_ids=baseline,
                recent_scrolls=scan_scrolls,
                history_depth=scan["depth"],
                staged=True,
            )
            if isinstance(discovery, dict):  # One-shot discovery providers.
                finished, report = True, discovery
            else:
                opened.callback(discovery.close)
                finished, report = _advance_discovery(discovery)
            args = (known, reachable, baseline, scan, output)
            if not finished and recent_only:
                finished, report = _advance_discovery(discovery, False)
            if not finished:
                accept_head(collection, report, known, reachable, baseline)
                waiting.append((collection, discovery, args))
                continue
            stopped = accept(collection, report, *args)
            if stopped:
                break

        # Both heads have now had an opportunity to finish before either source
        # advances into its historical window, on the very same tabs.
        for collection, discovery, args in waiting:
            remaining = max_seconds - (time.monotonic() - started)
            _, report = _advance_discovery(discovery, stopped is None and remaining >= 1)
            source_stop = accept(collection, report, *args)
            stopped = stopped or source_stop
    return stopped, fresh, updates


def _change_receipt(imported):
    return {
        "curation_entry_ids": [imported["entry"]] if imported.get("curation_changed") else [],
        "new_asset_ids": imported.get("new_asset_ids", []),
        "archive_changed": imported.get("archive_changed", False),
    }


def _merge_receipt(destination, receipt):
    for field in ("curation_entry_ids", "new_asset_ids"):
        if receipt[field]:
            destination[field] = list(dict.fromkeys([*destination.get(field, []), *receipt[field]]))
    if receipt["archive_changed"]:
        destination["archive_changed"] = True


def _recover_import(store, run):
    marker = run.get("pending_import")
    if marker is None:
        return
    archived_hash = digest(store.path)
    committed = archived_hash == marker["archive_sha256"]
    if committed:
        _merge_receipt(run, marker)
    elif archived_hash != marker["before_archive_sha256"]:
        raise ValueError("Archive changed before the pending sync import could be verified")
    del run["pending_import"]
    return marker if committed else None


def _settle_import(store, run, state, state_path):
    committed = _recover_import(store, run)
    if committed and (tid := run.pop("active", None)):
        if tid not in run["processed"]:
            run["processed"].append(tid)
        if committed.get("attempt"):
            state["attempts"].setdefault(tid, {}).update(committed["attempt"])
            atomic_json(state_path, state)


def settle_interrupted(store, run_id):
    """Resolve a commit before unrelated writers proceed, even with no browser."""
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid sync run ID")
    runtime = store.runtime / "sync"
    journal = runtime / run_id / "run.json"
    if not journal.is_file():
        return
    if not journal.resolve().is_relative_to(store.root):
        raise ValueError("Sync journal escapes archive root")
    with (runtime / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = load_json(journal)
        if run.get("pending_import"):
            state_path = store.root / "raw/sync-state.json"
            with store.writer():
                _settle_import(store, run, load_json(state_path), state_path)
                atomic_json(journal, run)


def _run(
    store,
    client,
    runtime,
    profile,
    collections,
    max_entries,
    max_seconds,
    max_pages,
    max_scrolls,
    scan_scrolls,
    max_total_scrolls,
    resume,
    run_id,
    started,
    recent_only,
):
    state_path = store.root / "raw/sync-state.json"
    if not state_path.resolve().is_relative_to(store.root):
        raise ValueError("Sync state path escapes archive root")
    legacy = runtime / "state.json"
    if not state_path.exists() and legacy.exists():
        # Old runtime state is retained as a migration backup. The new raw file
        # is authoritative from this atomic write onward, including after crash.
        atomic_json(state_path, load_json(legacy))
    state = (
        load_json(state_path)
        if state_path.exists()
        else {"schema_version": 1, "profile": profile, "pending": {}, "attempts": {}}
    )
    if state.get("schema_version") != 1 or state["profile"].lower() != profile.lower():
        raise ValueError("Sync state belongs to another account or schema")
    if resume is not None:
        if not isinstance(resume, str) or not re.fullmatch(r"[a-f0-9]{32}", resume):
            raise ValueError("Resume requires a reported sync run ID")
        run_id = resume
        run = load_json(runtime / run_id / "run.json")
        if (
            run["profile"].lower() != profile.lower()
            or run["collections"] != collections
            or run.get("recent_only", recent_only) != recent_only
        ):
            raise ValueError("Source configuration changed since this run")
    else:
        run_id = run_id or uuid.uuid4().hex
        run = {
            "schema_version": 1,
            "profile": profile,
            "collections": collections,
            "started_at": utcnow(),
            "recent_only": recent_only,
            "budget": {"entries": max_entries, "seconds": max_seconds},
            "discoveries": {},
            "processed": [],
            "failures": [],
        }
    folder = runtime / run_id
    folder.mkdir(exist_ok=resume is not None)
    if not folder.resolve().is_relative_to(runtime.resolve()):
        raise ValueError("Sync run directory escapes runtime")
    run_path = folder / "run.json"
    # A reported manual history run may be continued with a fresh allowance.
    # An interrupted daily slot shares one allowance across all invocations.
    billed = run.get("elapsed_seconds", 0) if recent_only else 0
    if recent_only and resume:
        budget = run.get("budget", {"entries": max_entries, "seconds": max_seconds})
        # A process kill can bypass finally. Never extend a timed slot past its
        # original wall-clock window, even while a page request was in flight.
        if run.get("started_at"):
            elapsed = time.time() - timestamp(run["started_at"]).timestamp()
            billed = min(budget["seconds"], max(billed, elapsed))
        max_seconds = min(max_seconds, budget["seconds"] - billed)
        if isinstance(client, ChromeDevTools):
            client.deadline = started + max_seconds
    _settle_import(store, run, state, state_path)
    attempted = set(run["processed"]) | {f["id"] for f in run["failures"] if "id" in f}
    if recent_only and resume:
        max_entries = min(max_entries, budget["entries"] - len(attempted))

    def checkpoint():
        run["elapsed_seconds"] = round(billed + time.monotonic() - started, 3)
        atomic_json(run_path, run)

    checkpoint()

    def before_commit(imported, before, after, outcome):
        run["pending_import"] = {
            "archive_sha256": after,
            "before_archive_sha256": before,
            **_change_receipt(imported),
            "attempt": outcome,
        }
        checkpoint()
    attempts_this_run = 0
    reconciled_requests = 0
    previous_failures = len(run["failures"])
    candidates = {}
    resumed_ids = (
        set(run["processed"]) | {f.get("id") for f in run["failures"]}
        | {run.get("active")}
        if resume is not None else set()
    )
    stopped = None
    discovery_updates = {}
    changes = {"curation_entry_ids": [], "new_asset_ids": [], "archive_changed": False}
    linked = []
    recent = {tid for ids in state.get("recent", {}).values() for tid in ids if tid in state["pending"]}
    if recent_only:
        for tid in recent:
            state["attempts"].setdefault(tid, {})["recent"] = True
    try:
        stopped, fresh, discovery_updates = _discover_collections(
            store, client, profile, collections, state, state_path, run,
            run_id, started, max_seconds, scan_scrolls, recent_only, checkpoint,
        )
        if stopped in (None, "browser_unavailable"):
            if recent_only:
                linked = _link_collections(store, run["discoveries"])
                if linked:
                    run["archive_changed"] = changes["archive_changed"] = True
            candidates, reconciled_requests = _capture_candidates(store.load(), state, collections)
            if recent_only:
                candidates = {tid: cols for tid, cols in candidates.items()
                              if state["attempts"].get(tid, {}).get("recent") or "manual" in cols}
            if reconciled_requests:
                atomic_json(state_path, state)
                run["reconciled_requests"] = (
                    run.get("reconciled_requests", 0) + reconciled_requests
                )
            # An interrupted daily attempt already owns one place in the budget.
            # Continue its checkpoint first, then prefer fresh discoveries.
            queue = sorted(
                candidates,
                key=lambda tid: (
                    recent_only and resume is not None and tid != run.get("active"),
                    tid not in fresh,
                    not (tid in state["pending"] and not state["attempts"].get(tid, {}).get("count")),
                    tid != run.get("active"),
                    not (resume is not None and tid in {
                        f.get("id") for f in run["failures"]
                    }),
                    state["attempts"].get(tid, {}).get("count", 0),
                    state["attempts"].get(tid, {}).get("at", ""),
                ),
            )
            for tid in queue:
                if recent_only and tid in attempted:
                    continue
                original = state["attempts"].get(tid)
                previous = original or {}
                if previous.get("paused"):
                    if recent_only or tid not in resumed_ids:
                        continue
                    previous = {**previous, "consecutive_failures": 0}
                remaining = int(max_seconds - (time.monotonic() - started))
                if attempts_this_run >= max_entries or remaining < 1:
                    stopped = stopped or (
                        "entry_budget"
                        if attempts_this_run >= max_entries
                        else "time_budget"
                    )
                    break
                capture_dir = (
                    store.root / previous["capture"]
                    if previous.get("capture")
                    else folder / ("capture-" + tid)
                )
                if not capture_dir.resolve().is_relative_to(runtime.resolve()):
                    raise ValueError("Capture path escapes sync runtime")
                can_resume = (capture_dir / "checkpoint.json").is_file()
                offline = stopped == "browser_unavailable"
                if offline and not can_resume:
                    continue
                if capture_dir.exists() and not can_resume:
                    capture_dir = folder / ("capture-" + tid + "-" + uuid.uuid4().hex)
                attempt = {
                    "count": previous.get("count", 0) + 1,
                    "at": utcnow(),
                    "capture": str(capture_dir.relative_to(store.root)),
                    "status": "interrupted",
                }
                if previous.get("recent"):
                    attempt["recent"] = True
                if not offline:
                    state["attempts"][tid] = attempt
                    atomic_json(state_path, state)
                    run["active"] = tid
                    checkpoint()
                report, outcome, imported = _capture_entry(
                    store, None if offline else client, tid, capture_dir, candidates[tid], previous,
                    before_commit=before_commit, resume=can_resume, max_pages=max_pages, max_scrolls=max_scrolls,
                    max_total_scrolls=max_total_scrolls, max_seconds=remaining,
                )
                if report is None:
                    continue  # This checkpoint still needs browser pages.
                if outcome is None or report.get("browser_error"):
                    stopped = "browser_unavailable"
                    run["failures"].append({"error": report.get("browser_error") or report["error"]})
                if outcome is None:
                    if report.get("observation_files"):
                        # Keep newly accepted evidence without charging an outage.
                        state["attempts"][tid] = {**(original or {}), "capture": attempt["capture"]}
                    elif original is not None:
                        state["attempts"][tid] = original
                    else:
                        state["attempts"].pop(tid, None)
                    run.pop("active", None)
                    atomic_json(state_path, state)
                    checkpoint()
                    continue
                attempt.update(outcome)
                if attempt["status"] == "observed":
                    attempt.pop("recent", None)
                if imported is not None:
                    receipt = _change_receipt(imported)
                    _merge_receipt(changes, receipt)
                    _merge_receipt(run, receipt)
                    run.pop("pending_import", None)
                    unhandled = [
                        c for c in state["pending"].get(tid, [])
                        if c not in candidates[tid]
                    ]
                    if unhandled:
                        state["pending"][tid] = unhandled
                    else:
                        state["pending"].pop(tid, None)
                    if tid not in run["processed"]:
                        run["processed"].append(tid)
                else:
                    if receipt := _recover_import(store, run):
                        _merge_receipt(changes, receipt)
                    run["failures"].append({"id": tid, "error": report.get("error", "capture failed")})
                if outcome.get("failure_reason") == "login_required":
                    stopped = "login_required"
                attempts_this_run += 1
                state["attempts"][tid] = attempt
                run.pop("active", None)
                checkpoint()
                atomic_json(state_path, state)
                if stopped and stopped != "browser_unavailable":
                    break
    except (
        CaptureError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.TimeoutExpired,
    ) as error:
        run["failures"].append({"error": str(error)})
        stopped = "failed"
    finally:
        atomic_json(state_path, state)
        run["stop_reason"] = stopped or "queue_processed"
        run["updated_at"] = utcnow()
        checkpoint()
    current = store.load()
    outstanding = pending(current)
    outstanding_ids, _ = _capture_candidates(current, state, collections)
    recent_left = {tid for tid, cols in outstanding_ids.items()
                   if state["attempts"].get(tid, {}).get("recent") or "manual" in cols}
    if recent_only:
        for name, scan in run["discoveries"].items():
            ids = set(scan.get("recent_ids", []))
            saved = {current["records"][e["record_id"]]["source_id"] for e in current["entries"].values()
                     if name in e["collections"] and current["records"][e["record_id"]]["source"] == "x"}
            scan["saved"] = len(saved & ids)
            scan["remaining"] = len(ids & recent_left)
            scan["paused"] = sum(bool(state["attempts"].get(i, {}).get("paused")) for i in ids & recent_left)
    paused = [
        {"id": tid, **{key: attempt[key] for key in (
            "failure_reason", "failure_details", "consecutive_failures"
        )}}
        for tid in candidates
        if (attempt := state["attempts"].get(tid, {})).get("paused")
    ]
    active_failures = [
        f
        for i, f in enumerate(run["failures"])
        if i >= previous_failures
        or (
            f.get("id") and state["attempts"].get(f["id"], {}).get("status") == "failed"
        )
        or (
            f.get("collection")
            and run["discoveries"].get(f["collection"], {}).get("status") == "failed"
        )
    ]
    partial = bool(
        stopped
        or active_failures
        or (recent_left or any(not run["discoveries"].get(c, {}).get("recent_observed") for c in collections)
            if recent_only else state["pending"] or outstanding["need_capture"]
            or any(d["status"] != "observed" for d in run["discoveries"].values()))
    )
    summary = {
        "run_id": run_id,
        "status": "partial" if partial else "ok",
        "coverage": "observed_only",
        "stop_reason": run["stop_reason"],
        "processed_this_invocation": attempts_this_run,
        "processed_total": len(run["processed"]),
        "elapsed_seconds": run["elapsed_seconds"],
        "linked_without_capture": linked,
        "remaining_recent": len(recent_left),
        "remaining_history": len(outstanding_ids.keys() - recent_left),
        "discoveries": run["discoveries"],
        "failures": active_failures,
        "paused": paused,
        "remaining_ready": len(recent_left - {item["id"] for item in paused}),
        "pending_discovered": len(state["pending"]),
        "reconciled_requests": reconciled_requests,
        "pending_counts": {k: len(v) for k, v in outstanding.items()},
        "needs_curation": outstanding["need_labels"],
        **changes,
        "recent_no_changes": all(
            discovery_updates.get(c, {}).get("recent_observed") is True
            and discovery_updates[c]["new_count"] == 0 for c in collections
        ),
        "report": str(run_path.relative_to(store.root)),
    }
    atomic_json(folder / "report.json", summary)
    return summary
