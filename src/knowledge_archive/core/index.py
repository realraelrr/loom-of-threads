"""Text is searchable as soon as the source commits. No browser, media or model."""
from contextlib import closing, contextmanager
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .model import timestamp, validate
from .store import digest

INDEX_VERSION = 3
# The existing audit is strictly older than 30/90 whole days.
REVIEW_DAYS = {"ephemeral": 31, "tactical": 91}


def deadlines(label, record):
    if not label or label["status"] != "active" or label["ttl"] not in REVIEW_DAYS:
        return None, None
    start = label.get("reviewed_at") or record["created_at"]
    if not start:
        return None, None
    due = timestamp(start) + timedelta(days=REVIEW_DAYS[label["ttl"]])
    grace = timedelta(days=14 if label["ttl"] == "tactical" else 0)
    return due.timestamp(), (due + grace).timestamp()


def record_file(rid):
    return "record-" + hashlib.sha256(rid.encode()).hexdigest() + ".md"


def record_search_text(record):
    return "\n\n".join(
        b["text"] if b["kind"] == "markdown" else b["alt"]
        for b in record["blocks"]
        if b["kind"] == "markdown" or b["kind"] == "image" and b.get("alt")
    )


def topic_index(data):
    return {s["id"]: (t, s) for t in data["taxonomy"] for s in t["subtopics"]}


SCHEMA = """
CREATE TABLE meta(source_sha256 TEXT NOT NULL);
CREATE TABLE records(id TEXT PRIMARY KEY, source TEXT, source_id TEXT, title TEXT,
    author_handle TEXT, created_at TEXT, body TEXT, source_url TEXT, coverage TEXT, file TEXT);
CREATE TABLE entries(id TEXT PRIMARY KEY, record_id TEXT REFERENCES records(id),
    l1_topic TEXT, l2_topic TEXT, ttl_type TEXT, status TEXT, audit_note TEXT,
    capture_state TEXT, title TEXT, body TEXT, l2 TEXT, collections TEXT,
    local_body TEXT, local_note TEXT, summary TEXT, reviewed_at TEXT,
    due_at REAL, retire_at REAL, hidden INTEGER, pinned INTEGER, capture_issues TEXT);
CREATE TABLE members(entry_id TEXT REFERENCES entries(id), record_id TEXT REFERENCES records(id),
    position INTEGER, PRIMARY KEY(entry_id,record_id));
CREATE TABLE related(entry_id TEXT REFERENCES entries(id), record_id TEXT REFERENCES records(id),
    role TEXT, PRIMARY KEY(entry_id,record_id,role));
CREATE VIEW sources AS
    SELECT entry_id,record_id,'member' AS role FROM members
    UNION ALL SELECT * FROM related;
CREATE VIEW catalog AS SELECT e.*,
    coalesce(due_at <= CAST(strftime('%s','now') AS INTEGER),0) AS needs_review,
    CASE
    WHEN hidden THEN 'hidden' WHEN pinned THEN 'pinned'
    WHEN status != 'active' THEN status WHEN ttl_type = 'leisure' THEN 'leisure'
    WHEN retire_at <= CAST(strftime('%s','now') AS INTEGER) THEN 'retired'
    WHEN due_at <= CAST(strftime('%s','now') AS INTEGER) THEN 'review'
    WHEN l2 IS NULL THEN 'inbox' ELSE 'active' END AS visibility
    FROM entries e;
CREATE VIEW daily_entries AS SELECT * FROM catalog
    WHERE visibility IN ('active','review','inbox','pinned');
CREATE VIEW daily_records AS SELECT * FROM records WHERE id IN
    (SELECT s.record_id FROM sources s JOIN daily_entries e ON e.id=s.entry_id);
"""


def make_db(path, data, l2_index, source_hash):
    with closing(sqlite3.connect(path)) as db:
        populate(db, data, l2_index, source_hash)


def populate(db, data, l2_index, source_hash):
    records = data["records"]
    texts = {rid: record_search_text(r) for rid, r in records.items()}
    with db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        db.execute(f"PRAGMA user_version={INDEX_VERSION}")
        db.execute("INSERT INTO meta VALUES (?)", (source_hash,))
        db.executemany("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?)", (
            (rid, r["source"], r["source_id"], r["title"], r["author"].get("handle"),
             r["created_at"], texts[rid], r["url"], r["coverage"], "records/" + record_file(rid))
            for rid, r in records.items()
        ))
        for eid, entry in data["entries"].items():
            label, local = entry.get("label") or {}, entry.get("local", {})
            topic, sub = l2_index.get(label.get("l2"), ({}, {}))
            r = records[entry["record_id"]]
            contexts = entry.get("context", [])
            related = {(k, "context") for k in contexts}
            parts = []
            for rid in [*entry["members"], *contexts]:
                member = rid in entry["members"]
                if member:
                    parts.append(texts[rid])
                for b in records[rid]["blocks"]:
                    if b["kind"] == "quote" and b["record_id"] in texts:
                        related.add((b["record_id"], "quote"))
                        if member:
                            parts.append("> " + texts[b["record_id"]].replace("\n", "\n> "))
            db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                eid, entry["record_id"], topic.get("name"), sub.get("name"), label.get("ttl"),
                label.get("status", "active"), label.get("note", ""), entry["capture_state"],
                local.get("title", r["title"]), "\n\n".join(filter(None, parts)), label.get("l2"),
                ",".join(entry["collections"]), local.get("body", ""), local.get("note", ""),
                "" if entry.get("curation_dirty") else entry.get("summary", ""), label.get("reviewed_at"), *deadlines(label, r),
                local.get("hidden", False), local.get("pinned", False),
                json.dumps(entry.get("capture_issues", {}), ensure_ascii=False),
            ))
            db.executemany("INSERT INTO members VALUES (?,?,?)",
                           [(eid, rid, i) for i, rid in enumerate(entry["members"])])
            db.executemany("INSERT INTO related VALUES (?,?,?)",
                           [(eid, rid, kind) for rid, kind in sorted(related)])
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Generated SQLite integrity check failed")


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def indexed(path, source_hash):
    try:
        with closing(readonly(path)) as db:
            return (db.execute("PRAGMA user_version").fetchone()[0] == INDEX_VERSION
                    and db.execute("SELECT source_sha256 FROM meta").fetchone() == (source_hash,))
    except sqlite3.Error:
        return False


def replace_index(store, data, source_hash, config_hash=None, *, maker=make_db):
    """Caller holds the single writer lock. Publish one fully closed SQLite file."""
    view = store.root / "view"
    dest = view / "archive.db"
    if view.is_symlink() or dest.is_symlink():
        raise ValueError("Generated view and index must not be symlinks")
    with tempfile.TemporaryDirectory(dir=store.root, prefix=".loom-index-") as folder:
        path = Path(folder) / "archive.db"
        maker(path, data, topic_index(data), source_hash)
        if digest(store.path) != source_hash or (
            config_hash is not None and digest(store.root / "archive.toml") != config_hash
        ):
            raise RuntimeError("Source/config changed during indexing; previous index retained")
        view.mkdir(exist_ok=True)
        os.replace(path, dest)


def ensure_index(store):
    path = store.root / "view/archive.db"
    if not indexed(path, digest(store.path)):
        with store.writer():
            data, source_hash = store.snapshot()
            validate(data, store)
            if not indexed(path, source_hash):
                replace_index(store, data, source_hash)
    return path


@contextmanager
def current_index(store):
    # A writer can be committing another post, or publishing a large batch.
    # Searches never take its lock and never replace the persistent index.
    path = store.root / "view/archive.db"
    if indexed(path, digest(store.path)):
        with closing(readonly(path)) as db:
            yield db, "published"
        return
    data, source_hash = store.snapshot()
    validate(data, store)
    with closing(sqlite3.connect(":memory:")) as db:
        populate(db, data, topic_index(data), source_hash)
        yield db, "snapshot"


def search(store, args):
    where, params = [], []
    if args.keywords:
        columns = ("r.title", "e.title", "e.body", "e.local_body", "e.local_note", "e.summary", "e.audit_note")
        where.append("(" + " OR ".join(
            f"instr(lower({col}),lower(?))>0" for _ in args.keywords for col in columns
        ) + ")")
        params.extend(word for word in args.keywords for _ in columns)
    for field, value in (("e.id", args.id), ("e.l2", args.l2), ("e.visibility", args.visibility),
                         ("r.author_handle", args.author)):
        if value is not None:
            where.append(field + "=?")
            params.append(value)
    if args.collection:
        where.append("instr(','||e.collections||',', ','||?||',')>0")
        params.append(args.collection)
    table = "catalog" if args.all else "daily_entries"
    query = f"""SELECT e.*,r.title AS source_title,r.source_url,r.author_handle,r.created_at,r.file
                FROM {table} e JOIN records r ON e.record_id=r.id
                WHERE {" AND ".join(where) or "1"}
                ORDER BY r.created_at DESC,e.id LIMIT ?"""
    with current_index(store) as (db, state):
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(query, [*params, args.limit])]
    for row in rows:
        row["collections"] = row["collections"].split(",")
        row["capture_issues"] = json.loads(row["capture_issues"])
        if not args.id:
            row["body"] = row["body"][:600]
            row["local_body"] = row["local_body"][:600]
    return {"results": rows, "count": len(rows), "index": state}
