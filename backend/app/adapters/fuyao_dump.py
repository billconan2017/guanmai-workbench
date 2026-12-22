"""Download a Fuyao Parquet dump without retaining a signed URL or passing on API headers."""
from __future__ import annotations

import hashlib
import http.client
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from app.adapters.fuyao import ReferenceUnavailable

KINDS = ("daily-k", "daily-k-10d", "adjustment-factors")
_LIMIT = 5 * 1024**3
_CHUNK = 512 * 1024


def _connect(url: str):
    # This is the official dump store. Do not follow redirects, forward auth, or
    # pass the signed URL to a client logger (the query contains credentials).
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc not in {"o.thsi.cn", "o.thsi.cn:443"}
                or not parts.path.endswith(".parquet") or parts.fragment or not parts.query):
            raise ValueError
        return http.client.HTTPSConnection(parts.hostname, timeout=45), parts.path + "?" + parts.query
    except (ValueError, TypeError, AttributeError):
        raise ReferenceUnavailable("unexpected dump location") from None


def _stream(url: str, target: Path):
    part = target.with_suffix(".part")
    marker = target.with_suffix(".resume")
    received = part.stat().st_size if part.is_file() else 0
    previous = marker.read_text().splitlines() if marker.is_file() else []
    headers = {"Accept-Encoding": "identity"}
    if (len(previous) == 2 and previous[1].isdigit() and 0 < received < int(previous[1])
            and re.fullmatch(r'"[a-zA-Z0-9._-]{1,128}"', previous[0])):
        headers.update({"Range": f"bytes={received}-", "If-Range": previous[0]})
    conn, path = _connect(url)
    try:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status not in (200, 206):
            if response.status == 416:
                marker.unlink(missing_ok=True)
            raise ReferenceUnavailable(f"dump transport HTTP {response.status}")
        size = int(response.getheader("Content-Length", "0"))
        etag = response.getheader("ETag", "")
        if response.status == 206:
            if ("Range" not in headers or etag != previous[0] or received + size != int(previous[1])
                    or response.getheader("Content-Range") !=
                    f"bytes {received}-{received + size - 1}/{received + size}"):
                marker.unlink(missing_ok=True)
                raise ReferenceUnavailable("invalid resumed dump range")
        else:
            # Truncate the old data before publishing the new entity tag.
            received = 0
            marker.unlink(missing_ok=True)
            part.write_bytes(b"")
        total = size + received
        if size <= 0 or total > _LIMIT:
            raise ReferenceUnavailable("invalid dump size")
        if re.fullmatch(r'"[a-zA-Z0-9._-]{1,128}"', etag):
            marker.write_text(f"{etag}\n{total}\n")
        with part.open("ab") as out:
            while chunk := response.read(_CHUNK):
                out.write(chunk)
                if out.tell() > total:
                    raise ReferenceUnavailable("dump larger than announced")
            out.flush()
            os.fsync(out.fileno())
        if part.stat().st_size != total:
            raise ReferenceUnavailable("short dump, resumable")
    finally:
        conn.close()
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with part.open("rb") as src:
        for chunk in iter(lambda: src.read(_CHUNK), b""):
            sha.update(chunk)
            md5.update(chunk)
    if re.fullmatch(r'"[0-9a-fA-F]{32}"', etag) and md5.hexdigest() != etag[1:-1].lower():
        marker.unlink(missing_ok=True)
        raise ReferenceUnavailable("dump checksum mismatch")
    digest = sha.hexdigest()
    final = target.parent / f"{target.name}-{digest}.parquet"
    if final.exists() and final.stat().st_size == total:
        with final.open("rb") as current:
            equal = hashlib.file_digest(current, "sha256").hexdigest() == digest
        if equal:
            part.unlink()
        else:
            os.replace(part, final)
    else:
        os.replace(part, final)
    marker.unlink(missing_ok=True)
    return {"sha256": digest, "bytes": total, "resumed_bytes": received, "file": final.name}


def download(kind: str, folder: Path):
    """Request a fresh ticket for this attempt. Reuse bytes only for the same object."""
    if kind not in KINDS:
        raise ValueError("unsupported dump")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        ticket = _ticket(kind)
        return _stream(ticket["presigned_url"], folder / kind)
    except ReferenceUnavailable:
        raise
    except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException) as exc:
        raise ReferenceUnavailable(f"dump not downloaded ({type(exc).__name__})") from None


def _ticket(kind: str):
    import httpx
    from app.adapters.fuyao import _credential, quota

    endpoint = f"https://fuyao.aicubes.cn/api/dump/market-dumps/{kind}/download-url"
    try:
        with quota('daily') as observe, httpx.Client(trust_env=False, timeout=15) as client:
            response = client.get(endpoint, headers={"X-api-key": _credential()})
            observe(response)
        if response.status_code != 200:
            raise ReferenceUnavailable(f"dump API HTTP {response.status_code}")
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise ReferenceUnavailable("dump API request failed") from None
    if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0:
        raise ReferenceUnavailable("dump API rejected request")
    return body["data"]
