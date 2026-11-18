"""Read-only integrity checks for content-addressed X capture bundles."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ...core.store import parse_archive, unique_object


CAPTURES = "raw/evidence/captures"
REFERENCE = re.compile(re.escape(CAPTURES) + r"/([0-9a-f]{64})")


def capture_fingerprint(file_hashes):
    manifest = json.dumps(file_hashes, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(manifest).hexdigest()


def observation_names(report):
    names = report.get("observation_files") if isinstance(report, dict) else None
    if not isinstance(names, list) or not names:
        raise ValueError("Capture report must name observation files")
    seen = {"report.json"}
    for name in names:
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or Path(name).name != name
            or "\\" in name
            or "\x00" in name
            or name in seen
        ):
            raise ValueError("Observation names must be unique relative filenames")
        seen.add(name)
    return names


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_file(directory, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Expected regular file: {name}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _inspect_bundle(parent, name):
    hashes = {}
    report_bytes = None
    with _directory(name, parent) as directory:
        for filename in sorted(os.listdir(directory)):
            with _regular_file(directory, filename) as stream:
                if filename == "report.json":
                    report_bytes = stream.read()
                    hashes[filename] = hashlib.sha256(report_bytes).hexdigest()
                else:
                    hashes[filename] = hashlib.file_digest(stream, "sha256").hexdigest()
    actual = capture_fingerprint(hashes)
    try:
        if report_bytes is None:
            raise ValueError("Missing report.json")
        report = json.loads(report_bytes, object_pairs_hook=unique_object)
        expected_files = {"report.json", *observation_names(report)}
        missing = sorted(expected_files - hashes.keys())
        unexpected = sorted(hashes.keys() - expected_files)
        if missing or unexpected:
            raise ValueError(f"Missing files: {missing}; unexpected files: {unexpected}")
    except (ValueError, RecursionError) as error:
        return actual, str(error)
    if actual != name:
        return actual, "Capture fingerprint does not match directory name"
    return actual, None


def verify_evidence(store):
    issues = []
    references = {}
    scanned = 0

    def issue(path, expected, actual, record_ids, detail):
        issues.append({
            "path": path,
            "expected": expected,
            "actual": actual,
            "record_ids": sorted(record_ids),
            "detail": detail,
        })

    with _directory(store.root) as root, _directory("raw", root) as raw:
        with _regular_file(raw, "archive.json") as stream:
            data = parse_archive(stream.read())
        records = data.get("records")
        if not isinstance(records, dict):
            raise ValueError("Archive records must be an object")
        for rid, record in records.items():
            if not isinstance(record, dict):
                issue(None, None, None, [rid], "Archive record must be an object")
                continue
            if record.get("source") != "x":
                continue
            if "evidence" not in record:
                if record.get("coverage") == "observed" or record.get("observed_at"):
                    issue(None, None, None, [rid], "Missing capture evidence reference")
                continue
            path = record["evidence"]
            match = REFERENCE.fullmatch(path) if isinstance(path, str) else None
            if match is None:
                issue(path, None, None, [rid], "Invalid capture evidence reference")
                continue
            references.setdefault(match[1], []).append(rid)

        found = set()
        try:
            with (
                _directory("evidence", raw) as evidence,
                _directory("captures", evidence) as captures,
            ):
                for name in sorted(os.listdir(captures)):
                    if name.startswith(".staging-"):
                        continue  # Ingest publishes bundles by renaming a temporary directory.
                    found.add(name)
                    scanned += 1
                    try:
                        actual, detail = _inspect_bundle(captures, name)
                    except (ValueError, OSError) as error:
                        actual, detail = None, str(error)
                    if detail:
                        issue(f"{CAPTURES}/{name}", name, actual,
                              references.get(name, []), detail)
        except FileNotFoundError:
            pass  # A legacy-only archive need not have a capture directory.
        except OSError as error:
            affected = [rid for ids in references.values() for rid in ids]
            issue(CAPTURES, None, None, affected, str(error))
            found.update(references)  # Contents were inaccessible; absence is unproven.
        for name in sorted(references.keys() - found):
            issue(f"{CAPTURES}/{name}", name, None, references[name],
                  "Missing capture bundle")

    return {
        "status": "partial" if issues else "ok",
        "scanned_bundles": scanned,
        "referenced_bundles": len(references),
        "issues": issues,
    }
