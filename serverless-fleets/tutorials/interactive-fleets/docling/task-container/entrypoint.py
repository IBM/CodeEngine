#!/usr/bin/env python3
"""
interactive-docling — fleet task (Python standard library only).

Converts one document with the worker's docling-serve (started by ../prehook.sh):

  argv[1]  {"batch_id": "b-…", "doc": n, "url": "https://…"}       downloaded
           {"batch_id": "b-…", "doc": n, "cos": "folder/file.pdf"}  read from the COS mount,
                                                                    below <COS_PREFIX>/uploads/
  output   <RESULTS_DIR>/<COS_PREFIX>/batches/<batch_id>/<n>/
             document.md, document.json   on success
             status.json                  always, written last: {"status": "completed" | "failed", …}

The function reads the batch status from these files, so status.json must come last.
"""

import base64
import datetime
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RESULTS_DIR = os.environ.get("RESULTS_DIR", "/data/results")  # COS mount
COS_PREFIX = os.environ.get("COS_PREFIX", "interactive-docling").strip("/")
DOCLING_URL = os.environ.get("DOCLING_URL", "http://host.containers.internal:5001").rstrip("/")
CONVERT_TIMEOUT = float(os.environ.get("CONVERT_TIMEOUT", "3600"))
DOWNLOAD_TIMEOUT = float(os.environ.get("DOWNLOAD_TIMEOUT", "120"))
MAX_BYTES = int(os.environ.get("MAX_DOWNLOAD_MB", "100")) * 1024 * 1024
BATCH_ID_RE = re.compile(r"^b-[0-9a-f]{32}$")


class ServiceUnavailable(Exception):
    """docling-serve is not reachable; the fleet retries the task."""


def log(msg: str) -> None:
    print(f"[task] {msg}", file=sys.stderr, flush=True)


def too_large() -> ValueError:
    return ValueError(f"document larger than {MAX_BYTES // (1024 * 1024)} MB")


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

def check_url(url: str) -> None:
    """Allow only https URLs whose host resolves to public addresses (the worker runs in a VPC)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"only https URLs are allowed: {url}")
    for *_, sockaddr in socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global:
            raise ValueError(f"{parsed.hostname} resolves to non-public address {ip}")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: Path) -> int:
    check_url(url)
    opener = urllib.request.build_opener(_CheckedRedirects)
    request = urllib.request.Request(url, headers={"User-Agent": "interactive-docling/1.0"})
    total = 0
    with opener.open(request, timeout=DOWNLOAD_TIMEOUT) as resp, open(dest, "wb") as fh:
        while chunk := resp.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_BYTES:
                raise too_large()
            fh.write(chunk)
    return total


def read_upload(key: str) -> tuple[Path, int]:
    """Path and size of an uploaded document; the key must stay below uploads/."""
    root = (Path(RESULTS_DIR) / COS_PREFIX / "uploads").resolve()
    path = (root / key).resolve()
    if root not in path.parents:
        raise ValueError(f"cos key must stay below {COS_PREFIX}/uploads/: {key}")
    if not path.is_file():
        raise FileNotFoundError(f"{COS_PREFIX}/uploads/{key} not found in the bucket")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise too_large()
    return path, size


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def convert(path: Path) -> tuple[str, dict, int]:
    """Convert with docling-serve → (Markdown, DoclingDocument, page count)."""
    body = json.dumps({
        "options": {"to_formats": ["md", "json"], "image_export_mode": "placeholder"},
        "sources": [{"kind": "file", "filename": path.name,
                     "base64_string": base64.b64encode(path.read_bytes()).decode()}],
        "target": {"kind": "inbody"},
    }).encode()
    request = urllib.request.Request(f"{DOCLING_URL}/v1/convert/source", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=CONVERT_TIMEOUT) as resp:
            result = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", errors="replace")
        raise RuntimeError(f"docling-serve HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, ConnectionError) as exc:
        raise ServiceUnavailable(f"docling-serve at {DOCLING_URL} not reachable: {exc}") from exc

    if result.get("status") not in ("success", "partial_success"):
        raise RuntimeError(f"conversion {result.get('status')}: {result.get('errors')}")
    document = result.get("document") or {}
    content = document.get("json_content") or {}
    return document.get("md_content") or "", content, len(content.get("pages") or {})


def convert_source(url, key) -> tuple[str, dict, int, int]:
    """Fetch and convert the task's document → (Markdown, DoclingDocument, pages, bytes)."""
    if (url is None) == (key is None):
        raise ValueError("the task needs exactly one of 'url' and 'cos'")
    if key is not None:
        if not isinstance(key, str):
            raise ValueError("cos must be a string")
        path, size = read_upload(key)
        return *convert(path), size
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"input{suffix if 1 < len(suffix) <= 6 else '.pdf'}"
        size = download(url, path)
        return *convert(path), size


def main(argv: list[str]) -> int:
    """Exit 0 when status.json was written (also for a failed document: a retry would fail
    again). Exit 1 if docling-serve is unreachable and 2 for an invalid task; the fleet
    retries both (--retrylimit)."""
    try:
        task = json.loads(argv[1])
        batch_id, doc = task["batch_id"], task["doc"]
        url, key = task.get("url"), task.get("cos")
    except (IndexError, ValueError, TypeError, KeyError, AttributeError) as exc:
        log(f"ERROR: argv[1] must be a JSON object with batch_id, doc and url or cos: {exc}")
        return 2
    if not (isinstance(batch_id, str) and BATCH_ID_RE.match(batch_id)
            and type(doc) is int and 0 <= doc < 10000):
        log(f"ERROR: invalid batch_id {batch_id!r} or doc {doc!r}")
        return 2  # no safe place for a status.json

    out_dir = Path(RESULTS_DIR) / COS_PREFIX / "batches" / batch_id / str(doc)
    out_dir.mkdir(parents=True, exist_ok=True)
    source = {"cos": key} if key is not None else {"url": url}
    status = {"batch_id": batch_id, "doc": doc, **source}
    log(f"batch {batch_id} doc {doc}: {source}")
    started = time.monotonic()
    try:
        markdown, document, pages, size = convert_source(url, key)
        (out_dir / "document.md").write_text(markdown, encoding="utf-8")
        (out_dir / "document.json").write_text(json.dumps(document), encoding="utf-8")
        status.update(status="completed", pages=pages, bytes=size)
    except ServiceUnavailable as exc:
        log(f"ERROR: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 — every document error is reported in status.json
        log(f"ERROR: {exc!r}")
        for name in ("document.md", "document.json"):  # results of an earlier attempt
            (out_dir / name).unlink(missing_ok=True)
        status.update(status="failed", error=f"{type(exc).__name__}: {exc}")

    status.update(duration_s=round(time.monotonic() - started, 1),
                  finished_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  processing_node=socket.gethostname())
    (out_dir / "status.json").write_text(json.dumps(status, indent=2), encoding="utf-8")
    log(f"{status['status']} in {status['duration_s']}s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
