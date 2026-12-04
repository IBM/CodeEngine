"""
interactive-docling dispatcher — Code Engine Function.

  POST /jobs                          {"documents": ["https://…/a.pdf", …]}
                                      → 202 {"job_id", "status", "documents", "status_url"}
  GET  /jobs/{job_id}                 job status aggregated from COS → 200 (404 unknown job)
  GET  /jobs/{job_id}/documents/{n}[?format=md|json]
                                      → 200 Markdown / DoclingDocument JSON,
                                        404 pending or unknown, 422 conversion failed

A job is N documents → N fleet tasks, submitted with one add_tasks call. The
function is stateless: COS holds everything under <COS_PREFIX>/jobs/<job_id>/
  manifest.json            written here — the list of documents ("should")
  <n>/status.json          written by the worker, last ("is")
  <n>/document.md|.json    written by the worker on success

See README.md for the full contract. Uses only the Python standard library.
"""

import datetime
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------------------
# Configuration (all set by ./deploy; CE_* are injected by Code Engine)
# ---------------------------------------------------------------------------

CE_API_BASE_URL      = os.environ.get("CE_API_BASE_URL", "").rstrip("/")
CE_PROJECT_ID        = os.environ.get("CE_PROJECT_ID", "")
FLEET_ID             = os.environ.get("FLEET_ID", "")
TRUSTED_PROFILE_NAME = os.environ.get("TRUSTED_PROFILE_NAME", "")
COS_BUCKET           = os.environ.get("COS_BUCKET", "")
COS_ENDPOINT         = os.environ.get("COS_ENDPOINT", "").rstrip("/")
COS_PREFIX           = os.environ.get("COS_PREFIX", "interactive-docling").strip("/")
API_TOKEN            = os.environ.get("API_TOKEN", "")  # empty → endpoint is unauthenticated
CR_TOKEN_FILENAME    = os.environ.get(
    "CR_TOKEN_FILENAME",
    "/var/run/secrets/codeengine.cloud.ibm.com/compute-resource-token/token",
)
IAM_TOKEN_URL        = "https://iam.cloud.ibm.com/identity/token"
ADD_TASKS_API_VERSION = "2025-07-10"

MAX_DOCUMENTS  = int(os.environ.get("MAX_DOCUMENTS", "100"))
MAX_URL_LENGTH = 2048

JOB_ID_RE = re.compile(r"^j-[0-9a-f]{32}$")
DOC_RE    = re.compile(r"^[0-9]{1,4}$")
FORMATS   = {"md": ("document.md", "text/markdown; charset=utf-8"),
             "json": ("document.json", "application/json")}


class UpstreamError(Exception):
    """A dependency (IAM, CE API, COS) failed in a way that waiting will not fix."""


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _http(method: str, url: str, headers: dict, body: bytes | None = None,
          timeout: float = 10) -> tuple[int, bytes]:
    """Perform an HTTP request; return (status, body). Raises UpstreamError on network errors."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=max(timeout, 1)) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"{method} {url} failed: {exc}") from exc


def _snippet(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")[:300]


# ---------------------------------------------------------------------------
# IAM (trusted profile via compute resource token) — cached per instance
# ---------------------------------------------------------------------------

_token_cache: dict = {"token": "", "expires": 0.0}


def _iam_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expires"] - 300:
        return _token_cache["token"]
    try:
        with open(CR_TOKEN_FILENAME, encoding="utf-8") as fh:
            cr_token = fh.read().strip()
    except OSError as exc:
        raise UpstreamError(
            f"compute resource token not readable at {CR_TOKEN_FILENAME} "
            f"(deployed with --trusted-profiles-enabled?): {exc}"
        ) from exc

    body = urllib.parse.urlencode({
        "grant_type":   "urn:ibm:params:oauth:grant-type:cr-token",
        "cr_token":     cr_token,
        "profile_name": TRUSTED_PROFILE_NAME,
    }).encode()
    status, data = _http("POST", IAM_TOKEN_URL, {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept":       "application/json",
    }, body, timeout=15)
    if status != 200:
        raise UpstreamError(f"IAM token exchange failed (HTTP {status}): {_snippet(data)}")
    payload = json.loads(data)
    _token_cache["token"] = payload["access_token"]
    _token_cache["expires"] = float(payload.get("expiration", time.time() + 1200))
    return _token_cache["token"]


# ---------------------------------------------------------------------------
# CE Fleet API
# ---------------------------------------------------------------------------

def _submit_tasks(job_id: str, documents: list[str]) -> None:
    """One fleet task per document, all in a single add_tasks call.

    The worker receives {"job_id", "doc", "source"} as argv[1].
    """
    url = (f"{CE_API_BASE_URL}/v2/projects/{CE_PROJECT_ID}/fleets/{FLEET_ID}"
           f"/add_tasks?version={ADD_TASKS_API_VERSION}")
    tasks = [{"idx": f"{job_id}-{n}",
              "args": [json.dumps({"job_id": job_id, "doc": n, "source": source})]}
             for n, source in enumerate(documents)]
    status, body = _http("POST", url, {
        "Content-Type":  "application/json",
        "Accept":        "application/json",
        "Authorization": f"Bearer {_iam_token()}",
    }, json.dumps({"tasks_specification": {"json": tasks}}).encode(), timeout=30)
    if not 200 <= status < 300:
        raise UpstreamError(f"CE add_tasks failed (HTTP {status}): {_snippet(body)}")


# ---------------------------------------------------------------------------
# COS (S3 API with IAM bearer token)
# ---------------------------------------------------------------------------

def _job_prefix(job_id: str) -> str:
    return f"{COS_PREFIX}/jobs/{job_id}/"


def _cos_url(key: str) -> str:
    return f"{COS_ENDPOINT}/{COS_BUCKET}/{urllib.parse.quote(key)}"


def _cos_get(key: str) -> bytes | None:
    """Return the object, or None if it does not exist (yet)."""
    status, body = _http("GET", _cos_url(key), {"Authorization": f"Bearer {_iam_token()}"})
    if status == 200:
        return body
    if status == 404 and b"NoSuchBucket" not in body:
        return None
    raise UpstreamError(f"COS GET {key} failed (HTTP {status}): {_snippet(body)}")


def _cos_put(key: str, data: bytes, content_type: str) -> None:
    status, body = _http("PUT", _cos_url(key), {
        "Authorization": f"Bearer {_iam_token()}",
        "Content-Type":  content_type,
    }, data)
    if not 200 <= status < 300:
        raise UpstreamError(f"COS PUT {key} failed (HTTP {status}): {_snippet(body)}")


def _cos_list(prefix: str) -> list[str]:
    """Return all object keys below prefix (ListObjectsV2, paginated)."""
    keys: list[str] = []
    token = ""
    while True:
        query = {"list-type": "2", "prefix": prefix}
        if token:
            query["continuation-token"] = token
        url = f"{COS_ENDPOINT}/{COS_BUCKET}?{urllib.parse.urlencode(query)}"
        status, body = _http("GET", url, {"Authorization": f"Bearer {_iam_token()}"})
        if status != 200:
            raise UpstreamError(f"COS list {prefix} failed (HTTP {status}): {_snippet(body)}")
        root = ET.fromstring(body)
        token = ""
        for el in root:
            tag = el.tag.rsplit("}", 1)[-1]  # strip XML namespace
            if tag == "Contents":
                keys += [c.text or "" for c in el if c.tag.rsplit("}", 1)[-1] == "Key"]
            elif tag == "NextContinuationToken":
                token = el.text or ""
        if not token:
            return keys


# ---------------------------------------------------------------------------
# Job state
# ---------------------------------------------------------------------------

def _read_manifest(job_id: str) -> dict | None:
    raw = _cos_get(_job_prefix(job_id) + "manifest.json")
    return json.loads(raw) if raw is not None else None


def _scan(job_id: str) -> tuple[set[int], set[int]]:
    """Return (finished, converted) document indexes from one COS listing.

    finished  = status.json exists (worker is done with it)
    converted = document.md exists (only written on success)
    """
    prefix = _job_prefix(job_id)
    finished, converted = set(), set()
    for key in _cos_list(prefix):
        parts = key[len(prefix):].split("/")
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        if parts[1] == "status.json":
            finished.add(int(parts[0]))
        elif parts[1] == "document.md":
            converted.add(int(parts[0]))
    return finished, converted


def _job_view(job_id: str, manifest: dict, finished: set[int], converted: set[int]) -> dict:
    sources = manifest.get("documents", [])
    documents = []
    for n, source in enumerate(sources):
        entry = {"doc": n, "source": source}
        if n not in finished:
            entry["status"] = "pending"
        elif n in converted:
            entry.update(status="completed", result_url=f"/jobs/{job_id}/documents/{n}")
        else:
            raw = _cos_get(f"{_job_prefix(job_id)}{n}/status.json")
            entry.update(status="failed", error=(json.loads(raw).get("error") if raw else None))
        documents.append(entry)

    total = len(sources)
    completed = sum(d["status"] == "completed" for d in documents)
    failed = sum(d["status"] == "failed" for d in documents)
    if completed + failed < total:
        status = "running"
    else:
        status = "completed" if failed == 0 else "completed_with_errors"
    return {"job_id": job_id, "status": status, "created_at": manifest.get("created_at"),
            "total": total, "completed": completed, "failed": failed,
            "pending": total - completed - failed, "documents": documents}


# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------

def _response(status: int, body, content_type: str = "application/json") -> dict:
    return {"statusCode": status, "headers": {"Content-Type": content_type}, "body": body}


def _error(status: int, message: str) -> dict:
    return _response(status, {"status": "error", "error": message})


def _missing_config() -> list[str]:
    required = {
        "CE_API_BASE_URL": CE_API_BASE_URL, "CE_PROJECT_ID": CE_PROJECT_ID,
        "FLEET_ID": FLEET_ID, "TRUSTED_PROFILE_NAME": TRUSTED_PROFILE_NAME,
        "COS_BUCKET": COS_BUCKET, "COS_ENDPOINT": COS_ENDPOINT, "COS_PREFIX": COS_PREFIX,
    }
    return [name for name, value in required.items() if not value]


def _authorized(params: dict) -> bool:
    if not API_TOKEN:
        return True
    headers = params.get("__ce_headers") or {}
    auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    if isinstance(auth, list):
        auth = auth[0] if auth else ""
    return hmac.compare_digest(str(auth).encode(), f"Bearer {API_TOKEN}".encode())


def _query(params: dict, name: str, default: str) -> str:
    """Query parameter: Code Engine passes it as a param and/or in the raw __ce_query."""
    if name in params:
        value = params[name]
    else:
        value = urllib.parse.parse_qs(str(params.get("__ce_query", ""))).get(name, [default])[0]
    if isinstance(value, list):
        value = value[0] if value else default
    return str(value)


def _validate_documents(documents) -> str | None:
    """Return an error message, or None if the list is valid."""
    if not isinstance(documents, list) or not documents:
        return "'documents' must be a non-empty list of https URLs"
    for i, url in enumerate(documents):
        if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
            return f"documents[{i}] must be a URL string of at most {MAX_URL_LENGTH} characters"
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return f"documents[{i}] must be an https URL"
    return None


def _handle_create_job(params: dict) -> dict:
    documents = params.get("documents")
    if documents is None and params.get("__ce_body"):
        # Code Engine hands over non-JSON (or non-object) bodies raw in __ce_body.
        return _error(400, "request body must be a JSON object (Content-Type: application/json)")
    problem = _validate_documents(documents)
    if problem:
        return _error(400, problem)
    if len(documents) > MAX_DOCUMENTS:
        return _error(413, f"at most {MAX_DOCUMENTS} documents per job")

    job_id = f"j-{uuid.uuid4().hex}"
    manifest = {"job_id": job_id,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "documents": documents}
    # Manifest first: once tasks run, GET /jobs/{id} must be able to see the job.
    _cos_put(_job_prefix(job_id) + "manifest.json", json.dumps(manifest, indent=2).encode(),
             "application/json")
    _submit_tasks(job_id, documents)
    print(f"[fn] created job {job_id} with {len(documents)} document(s)", flush=True)
    return _response(202, {"job_id": job_id, "status": "running", "documents": len(documents),
                           "status_url": f"/jobs/{job_id}"})


def _handle_get_job(job_id: str) -> dict:
    manifest = _read_manifest(job_id)
    if manifest is None:
        return _error(404, f"unknown job {job_id}")
    finished, converted = _scan(job_id)
    return _response(200, _job_view(job_id, manifest, finished, converted))


def _handle_get_document(params: dict, job_id: str, doc: str) -> dict:
    fmt = _query(params, "format", "md")
    if fmt not in FORMATS:
        return _error(400, "format must be 'md' or 'json'")
    prefix = f"{_job_prefix(job_id)}{int(doc)}/"

    raw_status = _cos_get(prefix + "status.json")
    if raw_status is None:
        manifest = _read_manifest(job_id)
        if manifest is None:
            return _error(404, f"unknown job {job_id}")
        if int(doc) >= len(manifest.get("documents", [])):
            return _error(404, f"job {job_id} has no document {doc}")
        return _response(404, {"job_id": job_id, "doc": int(doc), "status": "pending"})

    status = json.loads(raw_status)
    if status.get("status") != "completed":
        return _response(422, {"job_id": job_id, "doc": int(doc), "status": "failed",
                               "error": status.get("error")})
    filename, content_type = FORMATS[fmt]
    body = _cos_get(prefix + filename)
    if body is None:
        raise UpstreamError(f"{prefix}{filename} missing although status.json says completed")
    return _response(200, body.decode("utf-8"), content_type)


def main(params: dict) -> dict:
    started = time.monotonic()
    method = str(params.get("__ce_method", "")).upper()
    path = str(params.get("__ce_path", "")).strip("/")
    parts = path.split("/") if path else []

    missing = _missing_config()
    if missing:
        return _error(500, f"missing configuration: {', '.join(missing)}")
    if not _authorized(params):
        return _error(401, "missing or invalid 'Authorization: Bearer <token>' header")

    try:
        if not parts or parts[0] != "jobs" or len(parts) not in (1, 2, 4):
            return _error(404, "not found; use POST /jobs, GET /jobs/{id} or GET /jobs/{id}/documents/{n}")
        if len(parts) == 1:
            if method != "POST":
                return _error(405, "use POST /jobs to create a job")
            return _handle_create_job(params)

        job_id = parts[1]
        if not JOB_ID_RE.match(job_id):
            return _error(400, "invalid job id")
        if method != "GET":
            return _error(405, "use GET")
        if len(parts) == 2:
            return _handle_get_job(job_id)
        if parts[2] != "documents" or not DOC_RE.match(parts[3]):
            return _error(404, "not found; use GET /jobs/{id}/documents/{n}")
        return _handle_get_document(params, job_id, parts[3])
    except UpstreamError as exc:
        print(f"[fn] {method} /{path} upstream error: {exc}", flush=True)
        return _error(502, str(exc))
    finally:
        print(f"[fn] {method} /{path} done in {time.monotonic() - started:.2f}s", flush=True)
