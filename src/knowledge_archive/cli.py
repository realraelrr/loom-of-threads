"""Provider-independent archive commands; source adapters are dispatched here."""

import argparse
from datetime import datetime, timezone
import json
import sys
import sqlite3
from pathlib import Path
from .core.store import Store, atomic_json, load_json
from .core.curation import curate
from .core.model import validate, pending, timestamp
from .core.build import build
from .core.assets import fetch, verify_asset
from .core.entries import add, edit
from .core.index import deadlines, ensure_index, search


def archive_pending(store, data):
    result = pending(data)
    result["need_media"] = [
        aid for aid, asset in data["assets"].items() if not verify_asset(store, asset)
    ]
    return result


def execute(args):
    store = Store(args.root)
    result = _execute(store, args)
    if args.command in {"cleanup-apply", "ingest-x", "sync-x", "add", "edit", "hide", "restore",
                        "label", "synthesis", "curate", "fetch", "migrate-x"}:
        try:
            ensure_index(store)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            result.update(status="partial", index_error=str(exc))
    return result


def _execute(store, args):
    if args.command == "search":
        if not 1 <= args.limit <= 100 or any(not term.strip() for term in args.keywords):
            raise ValueError("Use nonempty keywords and a limit between 1 and 100")
        return search(store, args)
    if args.command == "add":
        from .adapters.x.ingest import post_identity

        return add(store, args.text, args.title, args.url, identity=post_identity(args.url))
    if args.command in {"hide", "restore"}:
        return edit(store, args.id, {"hidden": args.command == "hide"})
    if args.command == "edit":
        return edit(store, args.id, {key: val for key, val in vars(args).items()
                                     if key in ("title", "body", "note", "pinned") and val is not None})
    if args.command == "cleanup-preview":
        from .core.cleanup import preview

        plan = preview(store, load_json(args.request))
        output = args.output.resolve()
        if output.is_relative_to(store.root / "raw") or output == store.root / "archive.toml":
            raise ValueError("Cleanup preview output must not overwrite archive source or evidence")
        if output.exists():
            raise ValueError("Cleanup preview output already exists; choose a new plan path")
        atomic_json(output, plan)
        return {"plan_file": str(output), **plan}
    if args.command == "cleanup-apply":
        from .core.cleanup import apply

        return apply(store, load_json(args.request))
    if args.command == "sync-x":
        from .adapters.x.capture import ChromeDevTools
        from .adapters.x.sync import sync

        return sync(
            store,
            ChromeDevTools(args.devtools_command),
            max_entries=args.max_entries,
            max_seconds=args.max_seconds,
            max_pages=args.max_pages,
            max_scrolls=args.max_scrolls,
            scan_scrolls=args.scan_scrolls,
            max_total_scrolls=args.max_total_scrolls,
            resume=args.resume,
            run_id=args.run_id,
            recent_only=not args.history,
        )
    if args.command == "migrate-x":
        from .adapters.x.migrate import migrate

        return migrate(store)
    if args.command == "verify-evidence":
        from .adapters.x.evidence import verify_evidence

        return verify_evidence(store)
    if args.command == "ingest-x":
        from .adapters.x.ingest import ingest

        return ingest(store, args.capture, args.collection)
    if args.command == "build":
        return build(store)
    if args.command == "fetch":
        return fetch(store, automatic=args.auto, only=set(args.asset) if args.asset else None)
    if args.command == "curate":
        return curate(store, load_json(args.request))
    if args.command == "label":
        patch = {"l2": args.l2, "ttl": args.ttl, "status": args.status}
        if args.note is not None:
            patch["note"] = args.note
        if args.reviewed_at is not None:
            patch["reviewed_at"] = args.reviewed_at
        receipt = curate(store, {"labels": {args.id: patch}})
        return {"entry": args.id, "label": receipt["edits"][0]["after"]}
    if args.command == "synthesis":
        curate(store, {"synthesis": {args.l2: load_json(args.file)}})
        return {"l2": args.l2}
    data = store.load()
    validate(data, store)
    if args.command == "check":
        return {
            "entries": len(data["entries"]),
            "records": len(data["records"]),
            "assets": len(data["assets"]),
            "pending": archive_pending(store, data),
        }
    if args.command == "pending":
        return archive_pending(store, data)
    if args.command == "watermark":
        entries = [
            eid
            for eid, e in data["entries"].items()
            if args.collection in e["collections"]
        ]
        recent = [
            {
                "entry_id": eid,
                "source": data["records"][data["entries"][eid]["record_id"]]["source"],
                "source_id": data["records"][data["entries"][eid]["record_id"]][
                    "source_id"
                ],
            }
            for eid in entries[:20]
        ]
        return {
            "collection": args.collection,
            "recent_entry_ids": entries[:20],
            "recent_source_ids": [r["source_id"] for r in recent if r["source"] == "x"],
            "recent_entries": recent,
            "count": len(entries),
        }
    if args.command == "audit":
        now = datetime.now(timezone.utc)
        due = []
        for eid, e in data["entries"].items():
            lab = e.get("label")
            record = data["records"][e["record_id"]]
            review, retire = deadlines(lab, record)
            if review is not None and now.timestamp() >= review:
                start = lab.get("reviewed_at") or record["created_at"]
                due.append({"id": eid, "age_days": (now - timestamp(start)).days, "ttl": lab["ttl"],
                            "retirement_due": now.timestamp() >= retire})
        if args.due_only:
            return {"due": due}
        return {"due": due, "pending": archive_pending(store, data)}
    raise ValueError("Unsupported command")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("search", help="Find visible entries in the current archive")
    p.add_argument("keywords", nargs="*")
    for field in ("id", "l2", "author", "collection", "visibility"):
        p.add_argument("--" + field)
    p.add_argument("--all", action="store_true", help="Include hidden, retired and inactive entries")
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("add", help="Save local text or a URL")
    p.add_argument("text", nargs="?", default="")
    p.add_argument("--title", default="")
    p.add_argument("--url")
    p = sub.add_parser("edit", help="Edit local content, never imported evidence")
    p.add_argument("id")
    for field in ("title", "body", "note"):
        p.add_argument("--" + field)
    p.add_argument("--pin", action=argparse.BooleanOptionalAction, dest="pinned")
    for name in ("hide", "restore"):
        sub.add_parser(name).add_argument("id")
    p = sub.add_parser("fetch")
    p.add_argument("--asset", action="append", help="Fetch only these asset IDs")
    p.add_argument("--auto", action="store_true", help="Respect automatic media budget")
    for name in ["check", "pending", "build", "migrate-x"]:
        sub.add_parser(name)
    p = sub.add_parser("audit")
    p.add_argument("--due-only", action="store_true", help="Only list due labels and skip media verification")
    p = sub.add_parser("curate", help="Apply related labels and synthesis edits together and print their changes")
    p.add_argument("request", type=Path)
    sub.add_parser("verify-evidence", help="Verify all stored X capture bundle fingerprints")
    p = sub.add_parser("cleanup-preview", help="Preview exact entry removal; retains evidence and media")
    p.add_argument("request", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p = sub.add_parser("cleanup-apply", help="Apply a cleanup request after human confirmation")
    p.add_argument("request", type=Path)
    p = sub.add_parser("sync-x")
    p.add_argument("--history", action="store_true", help="Include independent history and coverage work")
    p.add_argument("--max-entries", type=int, default=20)
    p.add_argument("--max-seconds", type=int, default=900)
    p.add_argument("--max-pages", type=int, default=8)
    p.add_argument("--max-scrolls", type=int, default=6)
    p.add_argument("--scan-scrolls", type=int, default=30)
    p.add_argument("--max-total-scrolls", type=int, default=80)
    p.add_argument("--resume", metavar="RUN_ID")
    p.add_argument("--run-id", metavar="RUN_ID", help="Use a fresh caller-supplied run ID")
    p.add_argument("--devtools-command", nargs="+", default=["chrome-devtools"])
    p = sub.add_parser("watermark")
    p.add_argument("--collection", default="likes")
    p = sub.add_parser("ingest-x")
    p.add_argument("capture", type=Path)
    p.add_argument(
        "--collection", default="likes", choices=["likes", "reposts", "bookmarks"]
    )
    p = sub.add_parser("label")
    p.add_argument("id")
    p.add_argument("--l2", required=True)
    p.add_argument("--ttl", required=True)
    p.add_argument("--status", default="active")
    p.add_argument("--note")
    p.add_argument("--reviewed-at")
    p = sub.add_parser("synthesis")
    p.add_argument("l2")
    p.add_argument("file")
    args = parser.parse_args(argv)
    try:
        result = execute(args)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get("status") == "partial" else 0


if __name__ == "__main__":
    raise SystemExit(main())
