"""Apply one editorial batch and return its before/after receipt."""

from .model import validate
from .store import utcnow


def curate(store, request, *, expected_source=None):
    if not isinstance(request, dict) or set(request) - {"reason", "labels", "synthesis"}:
        raise ValueError("Curation accepts reason, labels and synthesis")
    labels = request.get("labels", {})
    syntheses = request.get("synthesis", {})
    if not isinstance(labels, dict) or not isinstance(syntheses, dict) or not (labels or syntheses):
        raise ValueError("Supply edits keyed by entry ID in labels or by topic ID in synthesis")
    reason = request.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("Curation reason must be text")

    edits = []
    with store.writer():
        data, expected = store.snapshot()
        if expected_source is not None and expected_source != expected:
            raise ValueError("Source changed since the saved editorial draft")
        for eid, patch in labels.items():
            if eid not in data["entries"]:
                raise ValueError(f"Unknown entry: {eid}")
            if (
                not isinstance(patch, dict)
                or not patch
                or set(patch) - {"l2", "status", "ttl", "note", "reviewed_at"}
            ):
                raise ValueError(f"Invalid label edit for {eid}")
            before = data["entries"][eid].get("label")
            after = {**(before or {}), **patch}
            data["entries"][eid]["label"] = after
            edits.append({"entry": eid, "before": before, "after": after})
        for l2, after in syntheses.items():
            before = data["synthesis"].get(l2)
            data["synthesis"][l2] = after
            edits.append({"l2": l2, "before": before, "after": after})
        validate(data, store)
        store.save(data, expected)
    return {"at": utcnow(), "reason": reason, "edits": edits}


def version(data, eid):
    """Version only the inputs that can affect this judgement, including user edits."""
    import hashlib
    import json

    e = data["entries"][eid]
    parts = [data["taxonomy"], e.get("label"), e.get("local"), e.get("summary"),
             e.get("curation_dirty"), e["members"], e.get("context"), e["capture_state"]]
    for rid in [*e["members"], *e.get("context", [])]:
        r = data["records"][rid]
        parts.append([r.get(k) for k in ("author", "created_at", "title", "blocks", "coverage", "issues")])
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _plain(text):
    return isinstance(text, str) and len(text) <= 1200 and not any(
        pattern in text for pattern in ("[#", "](", "<", "\n", "\r")
    )


def apply_increment(store, targets, items, save_receipt):
    """Validate per field, then atomically save one fully valid source document.

    Labels are add-only. An existing label or an editorial synthesis is never
    a writable target of automatic processing. The host owns request/response I/O.
    """
    from .model import STATUSES, TTL

    if not isinstance(items, dict):
        raise ValueError("Expected a map of numbered judgements")
    rejected = {key: ["unknown item"] for key in items.keys() - targets.keys()}
    edits = {}
    with store.writer():
        data, expected = store.snapshot()
        validate(data, store)
        topics = {s["id"] for t in data["taxonomy"] for s in t["subtopics"]}
        duplicates = {}
        for key, target in targets.items():
            eid = target["entry"]
            entry = data["entries"].get(eid)
            if not entry or version(data, eid) != target["version"]:
                rejected[key] = ["changed since request"]
                continue
            item = items.get(key)
            if not isinstance(item, dict):
                rejected[key] = ["missing or invalid item"]
                continue
            before = {k: entry.get(k) for k in ("label", "summary", "curation_dirty")}
            errors = []
            if not entry.get("label"):
                lab = item.get("label")
                if (isinstance(lab, dict) and not lab.keys() - {"l2", "ttl", "status", "note"}
                        and isinstance(lab.get("l2"), str) and lab["l2"] in topics
                        and isinstance(lab.get("ttl"), str) and lab["ttl"] in TTL
                        and isinstance(lab.get("status"), str) and lab["status"] in STATUSES
                        and _plain(lab.get("note", ""))
                        and (lab["status"] == "active" or lab.get("note", "").strip())):
                    if lab["status"] == "duplicate":
                        duplicates[key] = lab
                    else:
                        entry["label"] = lab
                else:
                    errors.append("invalid label")
            elif "label" in item:
                errors.append("existing label is protected")
            if entry.get("curation_dirty") or "summary" not in entry:
                if _plain(item.get("summary")) and not item.keys() - {"label", "summary", "duplicate_of"}:
                    entry["summary"] = item["summary"].strip()
                    entry.pop("curation_dirty", None)
                else:
                    errors.append("invalid summary or reference")
                    entry["curation_dirty"] = True
            if errors:
                rejected[key] = errors
            edits[key] = {"entry": eid, "before": before}
        # An optional duplicate must point at a kept entry in this exact batch.
        for key, label in duplicates.items():
            ref = items[key].get("duplicate_of")
            kept = targets.get(ref) if isinstance(ref, str) else None
            other = data["entries"].get(kept["entry"], {}).get("label") if kept else None
            if (ref in edits if kept else False) and other and other["status"] == "active" and other["l2"] == label["l2"]:
                data["entries"][targets[key]["entry"]]["label"] = {
                    **label, "note": label["note"] + f" [#{kept['entry']}]",
                }
            else:
                rejected.setdefault(key, []).append("no valid kept item")
        for key, change in list(edits.items()):
            entry = data["entries"][change["entry"]]
            change["after"] = {k: entry.get(k) for k in change["before"]}
            if change["before"] == change["after"]:
                del edits[key]
        validate(data, store)
        receipt = {"at": utcnow(), "before_sha256": expected, "edits": edits, "rejected": rejected}
        if edits:
            store.save(data, expected, before_replace=lambda after: save_receipt({**receipt, "after_sha256": after}))
        else:
            save_receipt({**receipt, "after_sha256": expected})
        return receipt
