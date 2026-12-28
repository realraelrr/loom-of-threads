"""User edits are separate from imported evidence and automatic summaries."""
from uuid import uuid4

from .model import validate, web_url
from .store import utcnow


def add(store, text, title, url, *, identity=None):
    if not (text.strip() or url):
        raise ValueError("Provide text or a source URL")
    if url:
        web_url(url)
    source, sid = identity or ("local", uuid4().hex)
    rid = f"{source}:{sid}"
    with store.writer():
        data, expected = store.snapshot()
        if any((item["source"], item["source_id"]) == (source, sid)
               for item in data.get("deleted_entries", {}).values()):
            raise ValueError("This source was removed by a confirmed cleanup")
        matches = [i for i, e in data["entries"].items() if e["record_id"] == rid]
        if len(matches) > 1 or not matches and rid in data["entries"]:
            raise ValueError("Ambiguous source identity")
        eid = matches[0] if matches else rid
        if not matches:
            data["records"].setdefault(rid, {
                "source": source, "source_id": sid, "url": url or "",
                "created_at": None if identity else utcnow(),
                "title": "" if identity else title,
                "author": {"id": None, "name": None, "handle": None},
                "coverage": "partial" if identity else "observed",
                "issues": ["manual_link_only"] if identity else [],
                "blocks": [] if identity else [{"kind": "markdown", "text": text}],
            })
            entry = {"record_id": rid, "members": [rid], "context": [], "collections": ["manual"],
                     "label": None, "capture_state": "partial" if identity else "observed"}
            if identity and (text or title):
                entry["local"] = {k: v for k, v in (("title", title), ("body", text)) if v}
            data["entries"] = {eid: entry, **data["entries"]}
        else:
            entry = data["entries"][eid]
            if title or text:
                raise ValueError(f"Already saved as {eid}. Use edit to change local content")
            if "manual" in entry["collections"]:
                return {"entry": eid, "added": False}
            entry["collections"].append("manual")
        validate(data, store)
        store.save(data, expected)
    return {"entry": eid, "added": not matches}


def edit(store, eid, patch):
    if not patch:
        raise ValueError("Supply a local edit")
    with store.writer():
        data, expected = store.snapshot()
        if eid not in data["entries"]:
            raise ValueError(f"Unknown entry: {eid}")
        entry = data["entries"][eid]
        record = data["records"][entry["record_id"]]
        patch = dict(patch)
        if record["source"] == "local":
            if "title" in patch:
                record["title"] = patch.pop("title")
            if "body" in patch:
                text = patch.pop("body")
                if not text.strip() and not record["url"]:
                    raise ValueError("A local note requires text or a URL")
                record["blocks"] = [{"kind": "markdown", "text": text}]
        if patch:
            entry.setdefault("local", {}).update(patch)
        validate(data, store)
        store.save(data, expected)
    return {"entry": eid, "local": entry.get("local", {})}
