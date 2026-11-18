"""Bounded account discovery and thread capture; semantic curation stays with Agent."""

import fcntl
import re
import subprocess
import time
import uuid

from .capture import CaptureError, capture_thread
from .discover import discover
from .ingest import ingest
from ...core.model import pending, validate
from ...core.store import atomic_json, load_json, utcnow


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
    if login:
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
            login or issues or exhausted or report.get("parse_error")
            or "progress_recompute_failed" in reasons or consecutive >= 3
        ),
    }


def _capture_entry(store, client, tid, directory, collections, previous, **capture_options):
    """Run one capture and determine its outcome from the committed entry."""
    result = None
    report = {}
    try:
        report = capture_thread(client, tid, directory, **capture_options)
        if report is None or report.get("stop_reason") == "browser_unavailable":
            return report, None
        if report["status"] in ("observed", "partial"):
            result = ingest(store, directory, collections)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        report = {
            **report,
            "status": "failed",
            "error": str(error),
            "parse_error": isinstance(error, (ValueError, KeyError, TypeError)),
        }
    status = result["capture_state"] if result is not None else report["status"]
    return report, {"status": status, **_failure_state(report, previous, result)}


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
):
    if (
        min(max_entries, max_seconds, max_pages, max_total_scrolls) < 1
        or min(max_scrolls, scan_scrolls) < 0
    ):
        raise ValueError("Sync budgets must be positive; scroll budgets may be zero")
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
            )
        finally:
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
            cols = [c for c in entry["collections"] if c in collections]
            if cols:
                candidates[record["source_id"]] = list(
                    dict.fromkeys(
                        [*candidates.get(record["source_id"], []), *cols]
                    )
                )
    return candidates, reconciled_requests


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
        ):
            raise ValueError("Source configuration changed since this run")
    else:
        run_id = uuid.uuid4().hex
        run = {
            "schema_version": 1,
            "profile": profile,
            "collections": collections,
            "started_at": utcnow(),
            "discoveries": {},
            "processed": [],
            "failures": [],
        }
    folder = runtime / run_id
    folder.mkdir(exist_ok=True)
    if not folder.resolve().is_relative_to(runtime.resolve()):
        raise ValueError("Sync run directory escapes runtime")
    run_path = folder / "run.json"
    atomic_json(run_path, run)
    started = time.monotonic()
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
    try:
        for collection in collections:
            if (
                collection in run["discoveries"]
                and run["discoveries"][collection]["status"] == "observed"
            ):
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
            scans = state.setdefault("scans", {})
            scan = scans.setdefault(
                collection, {"known_ids": sorted(known), "depth": 0}
            )
            # Until a scan reaches its old overlap, imported prefix IDs must not
            # become new stopping anchors or a deeper unseen tail is lost forever.
            # This also applies when that newly imported prefix was later deleted.
            atomic_json(state_path, state)
            evidence = store.root / "raw/evidence/discovery" / run_id
            if not evidence.resolve().is_relative_to(store.root):
                raise ValueError("Discovery evidence path escapes archive root")
            evidence.mkdir(parents=True, exist_ok=True)
            output = evidence / (collection + "-" + uuid.uuid4().hex)
            report = discover(
                client,
                profile,
                collection,
                output,
                set(scan["known_ids"]),
                max_scrolls=scan["depth"] + scan_scrolls,
                max_seconds=max(1, remaining // (len(collections) + 1)),
            )
            # Persist discoveries before marking the scan complete: a crash may
            # repeat a scan, but cannot silently discard discovered collection IDs.
            for tid in report["ids"]:
                if not isinstance(tid, str) or not tid.isascii() or not tid.isdigit():
                    raise ValueError("Discovery returned a non-decimal source ID")
                if tid not in known:
                    state["pending"][tid] = list(
                        dict.fromkeys([*state["pending"].get(tid, []), collection])
                    )
            if report["status"] == "observed":
                scans.pop(collection)
            else:
                scan["depth"] = max(
                    scan["depth"], len(report.get("observation_files", [])) - 1
                )
            atomic_json(state_path, state)
            run["discoveries"][collection] = {
                "status": report["status"],
                "stop_reason": report["stop_reason"],
                "count": len(report["ids"]),
                "path": str(output.relative_to(store.root)),
            }
            if report["status"] == "failed":
                run["failures"].append(
                    {
                        "collection": collection,
                        "error": report.get("error") or report["stop_reason"],
                        "details": report.get("failures", []),
                    }
                )
                # A broken list parser does not invalidate already known entry
                # IDs. Authentication/identity failures do affect the account.
                if report["stop_reason"] in (
                    "login_required",
                    "wrong_account",
                    "wrong_route",
                    "browser_unavailable",
                ):
                    stopped = report["stop_reason"]
            if report.get("browser_error") and stopped != "browser_unavailable":
                run["failures"].append({"collection": collection, "error": report["browser_error"]})
                stopped = stopped or "browser_unavailable"
            atomic_json(run_path, run)
            if stopped:
                break
        if stopped in (None, "browser_unavailable"):
            candidates, reconciled_requests = _capture_candidates(store.load(), state, collections)
            if reconciled_requests:
                atomic_json(state_path, state)
                run["reconciled_requests"] = (
                    run.get("reconciled_requests", 0) + reconciled_requests
                )
            # Fresh discoveries always precede interrupted work and retries.
            queue = sorted(
                candidates,
                key=lambda tid: (
                    not (tid in state["pending"] and tid not in state["attempts"]),
                    tid != run.get("active"),
                    not (resume is not None and tid in {
                        f.get("id") for f in run["failures"]
                    }),
                    state["attempts"].get(tid, {}).get("count", 0),
                    state["attempts"].get(tid, {}).get("at", ""),
                ),
            )
            for tid in queue:
                original = state["attempts"].get(tid)
                previous = original or {}
                if previous.get("paused"):
                    if tid not in resumed_ids:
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
                if not offline:
                    state["attempts"][tid] = attempt
                    atomic_json(state_path, state)
                    run["active"] = tid
                    atomic_json(run_path, run)
                report, outcome = _capture_entry(
                    store, None if offline else client, tid, capture_dir, candidates[tid], previous,
                    resume=can_resume, max_pages=max_pages, max_scrolls=max_scrolls,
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
                    atomic_json(run_path, run)
                    continue
                attempt.update(outcome)
                if report["status"] in ("observed", "partial"):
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
                    run["failures"].append({"id": tid, "error": report.get("error", "capture failed")})
                if outcome.get("failure_reason") == "login_required":
                    stopped = "login_required"
                attempts_this_run += 1
                state["attempts"][tid] = attempt
                atomic_json(state_path, state)
                run.pop("active", None)
                atomic_json(run_path, run)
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
        atomic_json(run_path, run)
    outstanding = pending(store.load())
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
        or state["pending"]
        or outstanding["need_capture"]
        or active_failures
        or any(d["status"] != "observed" for d in run["discoveries"].values())
    )
    summary = {
        "run_id": run_id,
        "status": "partial" if partial else "ok",
        "coverage": "observed_only",
        "stop_reason": run["stop_reason"],
        "processed_this_invocation": attempts_this_run,
        "processed_total": len(run["processed"]),
        "discoveries": run["discoveries"],
        "failures": active_failures,
        "paused": paused,
        "pending_discovered": len(state["pending"]),
        "reconciled_requests": reconciled_requests,
        "pending_counts": {k: len(v) for k, v in outstanding.items()},
        "needs_curation": outstanding["need_labels"],
        "report": str(run_path.relative_to(store.root)),
    }
    atomic_json(folder / "report.json", summary)
    return summary
