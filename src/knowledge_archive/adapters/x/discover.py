"""Discover explicit collection entries through a bounded visible-page scan."""

import json
import re
import subprocess
import time
import uuid
from importlib.resources import files
from pathlib import Path

from .capture import BrowserUnavailable, CaptureError, page_ids
from ...core.store import atomic_json, digest


OVERLAP = 20


def collection_script(profile, collection, token, scroll=False):
    reader = (
        files(__package__).joinpath("read_collection.js").read_text(encoding="utf-8")
    )
    args = json.dumps(profile) + "," + json.dumps(collection)
    guard = (
        "if(window["
        + json.dumps(token)
        + ']!==true)throw new Error("Discovery tab ownership lost");'
    )
    prefix = "async () => {" + guard + "const read = () => (" + reader + ")(" + args + ");"
    if scroll:
        return prefix + """
          const before = new Set(read().visible_ids), deadline = Date.now()+9000;
          let result;
          do {
            window.scrollBy({top: window.innerHeight*.75, behavior:"instant"});
            await new Promise(r => setTimeout(r, 350));
            result = read();
            if (result.page_state !== "content" || result.issues.length ||
                result.visible_ids.some(id => !before.has(id))) break;
          } while (Date.now() < deadline);
          return result;
        }"""
    return prefix + """
        const deadline=Date.now()+10000;
        let result;
        do {
            await new Promise(r=>setTimeout(r,250));
            result=read();
            if(!["unresolved","unresolved_account"].includes(result.page_state))break;
        }while(Date.now()<deadline);
        return result;
    }"""


def discover(
    client,
    profile,
    collection,
    output,
    known_ids,
    max_scrolls=40,
    max_seconds=180,
    overlap=OVERLAP,
    *,
    recent_ids=None,
    recent_scrolls=0,
    history_depth=0,
    staged=False,
):
    scan = _scan_collection(
        client, profile, collection, output, known_ids, max_scrolls, max_seconds,
        overlap, recent_ids, recent_scrolls, history_depth,
    )
    if staged:
        return scan
    try:
        while True:
            next(scan)
    except StopIteration as finished:
        return finished.value


def _scan_collection(
    client, profile, collection, output, known_ids, max_scrolls, max_seconds,
    overlap, recent_ids, recent_scrolls, history_depth,
):
    """Save evidence and return only IDs/report; never claim platform completeness.

    The overlap window counts distinct newly encountered selected IDs, not repeated
    virtualized frames. A quiet viewport is partial, never proof of collection end.
    """
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", profile):
        raise ValueError("Expected an X profile handle")
    if collection not in ("likes", "reposts"):
        raise ValueError("Supported collections: likes, reposts")
    if max_scrolls < 0 or max_seconds <= 0 or overlap < 2:
        raise ValueError("Invalid discovery budgets or overlap window")
    known = set(known_ids)
    if any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+", v) for v in known):
        raise ValueError("Known IDs must be decimal strings")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    token = "__loom_discovery_" + uuid.uuid4().hex
    report = {
        "schema_version": 1,
        "profile": profile,
        "collection": collection,
        "status": "interrupted",
        "coverage": "observed_only",
        "ids": [],
        "observation_files": [],
        "observation_hashes": {},
        "failures": [],
        "stop_reason": "interrupted",
    }
    page_id = None
    seen, visible, consecutive, recent_consecutive, idle = set(), set(), 0, 0, 0
    recent_done = recent_ids is None
    history_done = False
    head_checkpointed = False
    if not recent_done:
        report.update(recent_ids=[], recent_observed=False, recent_reliable=False)
    try:
        before = page_ids(client)
        url = f"https://x.com/{profile}/{collection}"
        pages = client.call("new_page", url, "--background", "--timeout=25000")["pages"]
        created = [p for p in pages if p["id"] not in before]
        if len(created) != 1:
            raise CaptureError("Cannot identify newly created discovery tab")
        page_id = created[0]["id"]
        routes = ["/" + profile.lower() + "/reposts"]
        if collection == "likes":
            routes = ["/" + profile.lower() + "/likes", "/i/history/likes"]
        claim = (
            '() => {const valid=location.hostname==="x.com"&&'
            + json.dumps([*routes, "/i/flow/login"])
            + '.includes(location.pathname.replace(/\\/$/,"").toLowerCase());'
            + "if(valid)Object.defineProperty(window,"
            + json.dumps(token)
            + ",{value:true,configurable:true});return {owned:valid};}"
        )
        if client.evaluate(page_id, claim).get("owned") is not True:
            raise CaptureError("Cannot establish discovery tab ownership")
        report["status"] = "partial"
        report["stop_reason"] = "scroll_budget"
        for step in range(max_scrolls + 1):
            if time.monotonic() - started >= max_seconds:
                report["stop_reason"] = "time_budget"
                break
            obs = client.evaluate(
                page_id, collection_script(profile, collection, token, step > 0)
            )
            name = f"observation-{step:04d}.json"
            atomic_json(output / name, obs)
            report["observation_files"].append(name)
            report["observation_hashes"][name] = digest(output / name)
            if obs["page_state"] != "content":
                report["stop_reason"] = obs["page_state"]
                report["status"] = (
                    "failed"
                    if not seen
                    or obs["page_state"]
                    in ("login_required", "wrong_account", "wrong_route")
                    else "partial"
                )
                break
            if obs.get("issues"):
                report["failures"].extend(obs["issues"])
            new_visible = set(obs["visible_ids"]) - visible
            visible.update(obs["visible_ids"])
            idle = 0 if new_visible else idle + 1
            recent_overlap = False
            for tid in obs["selected_ids"]:
                if tid in seen:
                    continue
                seen.add(tid)
                report["ids"].append(tid)
                consecutive = consecutive + 1 if tid in known else 0
                if not recent_done:
                    recent_consecutive = recent_consecutive + 1 if tid in recent_ids else 0
                    recent_overlap |= recent_consecutive >= overlap
            if step >= history_depth and consecutive >= overlap and not report["failures"]:
                history_done = True
            if not recent_done:
                if not report["failures"]:
                    report["recent_ids"] = report["ids"].copy()
                    report["recent_reliable"] = True
                    # An older verified overlap can bridge churn in a previously
                    # initialized head, provided every intervening frame was read.
                    report["recent_observed"] = recent_overlap or (
                        len(recent_ids) >= overlap and history_done
                    )
                recent_done = (
                    report["recent_observed"] or bool(report["failures"])
                    or (history_done and len(recent_ids) < overlap)
                )
            if history_done and recent_done:
                report["status"] = "observed"
                report["stop_reason"] = "known_overlap"
                break
            if not head_checkpointed and recent_ids is not None and (
                recent_done or step >= recent_scrolls
            ):
                # Park the same tab while the other source observes its head.
                # If the bridge was still out of reach, history keeps looking.
                atomic_json(output / "report.json", report)
                head_checkpointed = True
                parked_at = time.monotonic()
                continue_history = yield report
                started += time.monotonic() - parked_at
                if continue_history is False:
                    report["stop_reason"] = "history_deferred"
                    break
            if idle >= 3:
                report["stop_reason"] = "stalled_viewport"
                break
            # Makes interruption recoverable by an outer sync runner without
            # assuming that a partly scanned collection is already complete.
            atomic_json(output / "report.json", report)
    except (
        CaptureError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as error:
        report["status"] = "failed"
        report["stop_reason"] = "browser_unavailable" if isinstance(error, BrowserUnavailable) else "error"
        report["error"] = str(error)
    finally:
        if page_id is not None:
            try:
                if client.owns_page(page_id, token):
                    client.call("close_page", str(page_id))
                else:
                    report["failures"].append("tab_ownership_lost_not_closed")
            except (
                CaptureError,
                OSError,
                ValueError,
                subprocess.TimeoutExpired,
            ) as error:
                report["failures"].append("tab_cleanup_failed: " + str(error))
                if isinstance(error, BrowserUnavailable):
                    report["browser_error"] = str(error)
        if report["failures"] and report["status"] == "observed" and "browser_error" not in report:
            report["status"] = "partial"
        if report["status"] == "failed" and recent_ids is not None and not head_checkpointed:
            report.update(recent_ids=[], recent_observed=False, recent_reliable=False)
        report["failures"] = list(dict.fromkeys(report["failures"]))
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        atomic_json(output / "report.json", report)
    return report
