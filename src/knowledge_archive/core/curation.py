"""Apply one editorial batch and return its before/after receipt."""

from .model import validate
from .store import utcnow


def curate(store, request):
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
