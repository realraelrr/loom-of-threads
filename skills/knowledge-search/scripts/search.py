"""Read-only literal keyword lookup in a published Loom archive."""
import argparse
import json
import hashlib
from pathlib import Path
import sqlite3
from contextlib import closing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('keywords', nargs='+')
    parser.add_argument('--root', type=Path)
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--include-inactive', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.limit <= 100 or any(not word.strip() for word in args.keywords):
        parser.error('Use nonempty keywords and a limit between 1 and 100')
    root = args.root
    try:
        if root is None:
            config = Path.home() / '.config/loom-of-threads/config.json'
            if config.is_file():
                root = Path(json.loads(config.read_text())['default_archive'])
            elif (Path.cwd() / 'archive.toml').is_file() and (Path.cwd() / 'raw/archive.json').is_file():
                root = Path.cwd()
            else:
                raise ValueError('No default archive configured; provide --root')
        root = root.expanduser().resolve()
        view = root / 'view'
        db = view / 'archive.db'
        if not db.is_file():
            raise ValueError('Published archive.db is missing; run archive maintenance first')
        where = ' OR '.join('(instr(lower(r.title),lower(?))>0 OR instr(lower(r.body),lower(?))>0)' for _ in args.keywords)
        params = [word for word in args.keywords for _ in range(2)]
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            current = conn.execute("PRAGMA user_version").fetchone()[0] >= 2
            source = root / "raw/archive.json"
            fresh = None
            if current and source.is_file():
                fresh = conn.execute("SELECT source_sha256 FROM meta").fetchone()[0] == hashlib.sha256(source.read_bytes()).hexdigest()
            records = "daily_records" if current and not args.include_inactive else "records"
            entries = "daily_entries" if current and not args.include_inactive else "entries"
            visibility = ""
            if not current and not args.include_inactive:
                visibility = "AND EXISTS(SELECT 1 FROM members m JOIN entries e ON e.id=m.entry_id WHERE m.record_id=r.id AND e.status='active' AND e.ttl_type!='leisure')"
            rows = conn.execute(f'SELECT r.id,r.title,r.author_handle,r.created_at,r.source_url,r.coverage,r.file,substr(r.body,1,700) AS excerpt FROM {records} r WHERE ({where}) {visibility} ORDER BY r.created_at DESC,r.id LIMIT ?', [*params, args.limit]).fetchall()
            results = []
            for row in rows:
                result = dict(row)
                path = view / result.pop('file')
                result['local_file'] = str(path) if path.is_file() else None
                result['entries'] = [dict(e) for e in conn.execute(f'SELECT e.id,e.l2_topic,e.status,e.capture_state FROM members m JOIN {entries} e ON e.id=m.entry_id WHERE m.record_id=? ORDER BY e.id', (row['id'],))]
                if current:
                    result["related"] = [dict(e) for e in conn.execute(
                        f"SELECT e.id,m.role FROM related m JOIN {entries} e ON e.id=m.entry_id WHERE m.record_id=? ORDER BY e.id",
                        (row["id"],))]
                results.append(result)
        response = {"archive": str(root), "view": str(view), "results": results, "limit": args.limit, "current": fresh}
        if fresh is False:
            response["warning"] = "索引落后于本地归档。可用 loom search 查询当前已提交的内容。"
        print(json.dumps(response, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f'Cannot search archive: {error}\n')


if __name__ == '__main__':
    raise SystemExit(main())
