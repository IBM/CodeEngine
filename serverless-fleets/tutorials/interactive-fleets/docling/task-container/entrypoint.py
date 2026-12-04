#!/usr/bin/env python3
"""
Fleet task — interactive-docling sample (thin client, stdlib only).

The conversion itself runs in docling-serve, started once per worker by the
prehook (../prehook.sh) and reachable at DOCLING_URL. This task:
  1. downloads the document (https only, public addresses only, max. size)
  2. sends it to docling-serve (POST /v1/convert/source, Markdown + JSON)
  3. writes the results to the COS mount

Input : argv[1] = {"job_id": "j-…", "doc": <n>, "source": "https://…"}  (from the function)
Output: ${RESULTS_DIR}/${COS_PREFIX}/jobs/<job_id>/<n>/       (RESULTS_DIR is the COS mount)
          document.md     Markdown export                      — only on success
          document.json   DoclingDocument (lossless structure) — only on success
          status.json     written LAST, marks the document as finished:
                          {"status": "completed", "pages", "bytes", …} or
                          {"status": "failed", "error", …}

The function derives the job status from which of these files exist, so the
order (results first, status.json last) is part of the contract.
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

RESULTS_DIR = os.environ.get("RESULTS_DIR", "/data/results")
COS_PREFIX = os.environ.get("COS_PREFIX", "interactive-docling").strip("/")
DOCLING_URL = os.environ.get("DOCLING_URL", "http://host.containers.internal:5001").rstrip("/")
CONVERT_TIMEOUT = float(os.environ.get("CONVERT_TIMEOUT", "3600"))
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_MB", "100")) * 1024 * 1024
DOWNLOAD_TIMEOUT = float(os.environ.get("DOWNLOAD_TIMEOUT", "120"))
JOB_ID_RE = re.compile(r"^j-[0-9a-f]{32}$")


class ServiceUnavailable(Exception):
    """docling-serve on this worker is not reachable — let the fleet retry the task."""


def log(msg: str) -> None:
    print(f"[task] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Download (with SSRF guard: workers run inside the VPC)
# ---------------------------------------------------------------------------

def check_url(url: str) -> None:
    """Allow only https URLs whose host resolves exclusively to public addresses."""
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
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"document larger than {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB")
            fh.write(chunk)
    return total


# ---------------------------------------------------------------------------
# Conversion via the worker's docling-serve
# ---------------------------------------------------------------------------

def convert(path: Path) -> tuple[str, dict, int]:
    """Convert one document → (markdown, DoclingDocument dict, page count)."""
    body = json.dumps({
        "options": {"to_formats": ["md", "json"], "image_export_mode": "placeholder"},
        "sources": [{"kind": "file", "filename": path.name,
                     "base64_string": base64.b64encode(path.read_bytes()).decode()}],
        "target": {"kind": "inbody"},  # results in the response, not as presigned URLs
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


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_atomic(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    try:
        os.replace(tmp, path)  # publish atomically where the mount supports it
    except OSError as exc:
        log(f"WARN: rename not supported on mount ({exc}); writing in place")
        path.write_text(content, encoding="utf-8")
        tmp.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    try:
        task = json.loads(argv[1])
        job_id, doc, source = task["job_id"], task["doc"], task.get("source")
    except (IndexError, ValueError, TypeError, KeyError) as exc:
        log(f"ERROR: argv[1] must be a JSON object with job_id, doc, source: {exc}")
        return 2
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id) \
            or not isinstance(doc, int) or isinstance(doc, bool) or not 0 <= doc < 10000:
        log(f"ERROR: invalid job_id {job_id!r} or doc {doc!r}")
        return 2  # nowhere safe to write a result

    out_dir = Path(RESULTS_DIR) / COS_PREFIX / "jobs" / job_id / str(doc)
    out_dir.mkdir(parents=True, exist_ok=True)
    log(f"job {job_id} doc {doc}: {source}")
    started = time.monotonic()
    status: dict = {"job_id": job_id, "doc": doc, "source": source}
    try:
        if not isinstance(source, str):
            raise ValueError("source must be a URL string")
        suffix = Path(urllib.parse.urlsplit(source).path).suffix.lower()
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / f"input{suffix if 1 < len(suffix) <= 6 else '.pdf'}"
            size = download(source, local)
            log(f"downloaded {size} bytes, converting via {DOCLING_URL}")
            markdown, document, pages = convert(local)
        write_atomic(out_dir / "document.md", markdown)
        write_atomic(out_dir / "document.json", json.dumps(document))
        status.update(status="completed", pages=pages, bytes=size)
    except ServiceUnavailable as exc:
        # Not the document's fault: exit != 0 without a status, so the fleet retries.
        log(f"ERROR: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 — every failure must reach the caller
        log(f"ERROR: {exc!r}")
        for name in ("document.md", "document.json"):  # leftovers of an earlier attempt
            (out_dir / name).unlink(missing_ok=True)
        status.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    status["duration_s"] = round(time.monotonic() - started, 1)
    status["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    status["processing_node"] = socket.gethostname()

    write_atomic(out_dir / "status.json", json.dumps(status, indent=2))
    log(f"wrote {out_dir}/status.json status={status['status']} in {status['duration_s']}s")
    # Exit 0 even for status=failed: the failure is reported to the caller and a
    # fleet retry would only repeat it. Crashes and an unreachable docling-serve
    # exit != 0 and are retried by the fleet (--retrylimit).
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
