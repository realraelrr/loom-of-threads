"""Content-verified local assets with an explicit download host policy."""

import http.client
import os
import tempfile
import urllib.request
from urllib.parse import urlsplit
from .store import digest
from .model import validate


class HostPolicy(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed):
        if not isinstance(allowed, list) or any(
            not isinstance(host, str) for host in allowed
        ):
            raise ValueError("media_hosts must be a list of hostnames")
        self.allowed = set(allowed)

    def check(self, url):
        p = urlsplit(url)
        if (
            p.scheme != "https"
            or p.hostname not in self.allowed
            or p.username
            or p.password
            or p.port not in (None, 443)
        ):
            raise ValueError("Media URL is outside configured HTTPS hosts")

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def media_header(path, kind):
    """Recognize supported containers; this is not a full codec integrity test."""
    with open(path, "rb") as stream:
        head = stream.read(32)
    if kind == "video":
        return (
            len(head) >= 12
            and head[4:8] == b"ftyp"
            and int.from_bytes(head[:4], "big") >= 12
        )
    return (
        head.startswith(b"\xff\xd8\xff")
        or head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith((b"GIF87a", b"GIF89a"))
        or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
    )


def verify_asset(store, a):
    p = store.asset_path(a)
    return (
        p.is_file()
        and p.stat().st_size > 0
        and a.get("sha256") == digest(p)
        and a.get("size") == p.stat().st_size
        and media_header(p, a["kind"])
    )


def available_bytes(store, config):
    cap = config.get("auto_media_bytes")
    if cap is None:
        return None
    if type(cap) is not int or cap < 0:
        raise ValueError("auto_media_bytes must be a nonnegative integer")
    used = sum(p.stat().st_size for p in store.media.iterdir() if p.is_file()) if store.media.is_dir() else 0
    return max(0, cap - used)


def inspect_assets(store, data, config, previous=None):
    """Cache verified file identities in the disposable publication manifest only."""
    previous = previous if isinstance(previous, dict) else {}
    try:
        free = available_bytes(store, config)
        limit = config.get("max_asset_bytes", 1024 * 1024 * 1024)
        if type(limit) is not int or limit <= 0:
            raise ValueError("Invalid download limit")
    except (OSError, ValueError):
        free, limit = 0, None
    result = {}
    for aid, a in data["assets"].items():
        try:
            path = store.asset_path(a)
            if not path.is_file() or not a.get("sha256"):
                minimum = a.get("size") or a.get("min_bytes", 1)
                if limit is None:
                    result[aid] = "budget_unavailable"
                elif minimum > limit or free is not None and free < minimum:
                    result[aid] = "deferred"
                else:
                    result[aid] = "missing"
                continue
            stat = path.stat()
            stamp = [a["sha256"], stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
            cached = stat.st_size == a["size"] and previous.get(aid) == stamp
            result[aid] = stamp if cached or verify_asset(store, a) else "mismatch"
        except OSError:
            result[aid] = "unreadable"
    return result


def fetch_assets(store, data, config, *, automatic=False, only=None):
    store.media.mkdir(parents=True, exist_ok=True)
    policy = HostPolicy(config.get("media_hosts", []))
    limit = config.get("max_asset_bytes", 1024 * 1024 * 1024)
    if type(limit) is not int or limit <= 0:
        raise ValueError("max_asset_bytes must be a positive integer")
    opener = urllib.request.build_opener(policy)
    failures = []
    remaining = available_bytes(store, config) if automatic else None
    for aid, a in sorted(data["assets"].items(), key=lambda item: item[1]["kind"] == "video"):
        if only is not None and aid not in only:
            continue
        dest = store.asset_path(a)
        if a.get("sha256") and dest.exists():
            if not verify_asset(store, a):
                failures.append(
                    {"asset": aid, "reason": "local_hash_or_format_mismatch"}
                )
            continue
        minimum = a.get("size") or a.get("min_bytes", 1)
        if automatic and (minimum > limit or remaining is not None and remaining < minimum):
            continue
        tmp = None
        try:
            policy.check(a["url"])
            fd, tmp = tempfile.mkstemp(prefix=".download-", dir=store.media)
            with (
                os.fdopen(fd, "wb") as out,
                opener.open(
                    urllib.request.Request(
                        a["url"], headers={"User-Agent": "KnowledgeArchive/0.1"}
                    ),
                    timeout=30,
                ) as response,
            ):
                if (
                    response.status != 200
                    or response.headers.get("Content-Range") is not None
                ):
                    raise ValueError(
                        "Expected a complete HTTP 200 response, not a partial asset"
                    )
                mime = response.headers.get_content_type()
                if not mime.startswith("image/" if a["kind"] == "image" else "video/"):
                    raise ValueError(f"Unexpected media MIME: {mime}")
                expected = response.headers.get("Content-Length")
                if expected is not None and int(expected) > limit:
                    if automatic:
                        a["min_bytes"] = int(expected)
                        continue
                    raise ValueError("Asset exceeds configured download size limit")
                if expected is not None and remaining is not None and int(expected) > remaining:
                    a["min_bytes"] = int(expected)
                    continue
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if automatic and (total > limit or remaining is not None and total > remaining):
                        a["min_bytes"] = total
                        break
                    if total > limit:
                        raise ValueError("Asset exceeds configured download size limit")
                    out.write(chunk)
                if automatic and (total > limit or remaining is not None and total > remaining):
                    continue
                if total == 0 or (expected is not None and total != int(expected)):
                    raise ValueError("Empty or truncated asset response")
            if not media_header(tmp, a["kind"]):
                raise ValueError("Unsupported or invalid media container header")
            sha = digest(tmp)
            if a.get("sha256") and a["sha256"] != sha:
                raise ValueError(
                    "Remote bytes differ from archived digest; preserving evidence"
                )
            if dest.exists():
                if digest(dest) != sha:
                    raise ValueError("Local bytes differ from download; preserving existing file")
            else:
                os.replace(tmp, dest)
                if remaining is not None:
                    remaining -= total
            a.update(sha256=sha, size=total)
            a.pop("min_bytes", None)
        except (OSError, ValueError, http.client.HTTPException) as error:
            failures.append({"asset": aid, "reason": str(error)})
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
    return failures


def fetch(store, *, automatic=False, only=None):
    with store.writer():
        data, expected = store.snapshot()
        validate(data, store)
        if only is not None and only - data["assets"].keys():
            raise ValueError("Unknown asset ID")
        prior = {aid: dict(a) for aid, a in data["assets"].items()}
        try:
            failures = fetch_assets(store, data, store.config(), automatic=automatic, only=only)
        finally:
            # Preserve all completed validations even if a later download is interrupted.
            if prior != data["assets"]:
                validate(data, store)
                store.save(data, expected)
        free = available_bytes(store, store.config()) if automatic else None
        deferred = [aid for aid, a in data["assets"].items()
                    if not store.asset_path(a).is_file() and (a.get("min_bytes")
                        or free is not None and free < (a.get("size") or 1))]
        return {"failures": failures, "deferred": deferred, "status": "partial" if failures else "ok"}
