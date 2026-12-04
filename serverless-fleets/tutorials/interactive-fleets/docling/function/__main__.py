"""
interactive-docling — Code Engine Function (Python standard library only).

  POST /batches                         {"documents_url": [...], "documents_cos": [...]}
                                        → 202 {"batch_id", "status", "documents"}
  GET  /batches/{id}                    → 200 batch status
  GET  /batches/{id}/documents/{n}      → 200 Markdown (?format=json: DoclingDocument),
                                          404 pending, 422 failed

A batch of N documents becomes N fleet tasks in the fleet batch <batch_id>, with
task index n = document number. The function keeps no state; everything lives in
COS under <COS_PREFIX>/batches/<batch_id>/ (see README.md, "Bucket layout").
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

# Set by ./deploy; CE_* are injected by Code Engine.
CE_API_BASE_URL      = os.environ.get("CE_API_BASE_URL", "").rstrip("/")
CE_PROJECT_ID        = os.environ.get("CE_PROJECT_ID", "")
FLEET_ID             = os.environ.get("FLEET_ID", "")
TRUSTED_PROFILE_NAME = os.environ.get("TRUSTED_PROFILE_NAME", "")
COS_BUCKET           = os.environ.get("COS_BUCKET", "")
COS_ENDPOINT         = os.environ.get("COS_ENDPOINT", "").rstrip("/")
COS_PREFIX           = os.environ.get("COS_PREFIX", "interactive-docling").strip("/")
API_TOKEN            = os.environ.get("API_TOKEN", "")
MAX_DOCUMENTS        = int(os.environ.get("MAX_DOCUMENTS", "100"))
CR_TOKEN_FILENAME    = os.environ.get(
    "CR_TOKEN_FILENAME", "/var/run/secrets/codeengine.cloud.ibm.com/compute-resource-token/token")

IAM_TOKEN_URL         = "https://iam.cloud.ibm.com/identity/token"
ADD_TASKS_API_VERSION = "2025-07-10"
MAX_URL_LENGTH        = 2048
MAX_KEY_LENGTH        = 512
BATCH_ID_RE           = re.compile(r"^b-[0-9a-f]{32}$")
DOC_RE                = re.compile(r"^[0-9]{1,4}$")
FORMATS               = {"md": ("document.md", "text/markdown; charset=utf-8"),
                         "json": ("document.json", "application/json")}


class UpstreamError(Exception):
    """IAM, the Code Engine API or COS failed (→ HTTP 502)."""


# ---------------------------------------------------------------------------
# HTTP and IAM
# ---------------------------------------------------------------------------

def _http(method: str, url: str, headers: dict, body: bytes | None = None,
          timeout: float = 10) -> tuple[int, bytes]:
    """Return (status, body); raise UpstreamError on network errors."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"{method} {url} failed: {exc}") from exc


def _snippet(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")[:300]


_token_cache = {"token": "", "expires": 0.0}


def _iam_token() -> str:
    """IAM token of the trusted profile, exchanged for the compute resource token and cached."""
    if _token_cache["token"] and time.time() < _token_cache["expires"] - 300:
        return _token_cache["token"]
    try:
        with open(CR_TOKEN_FILENAME, encoding="utf-8") as fh:
            cr_token = fh.read().strip()
    except OSError as exc:
        raise UpstreamError(f"compute resource token not readable at {CR_TOKEN_FILENAME}: {exc}") from exc

    body = urllib.parse.urlencode({"grant_type": "urn:ibm:params:oauth:grant-type:cr-token",
                                   "cr_token": cr_token, "profile_name": TRUSTED_PROFILE_NAME}).encode()
    status, data = _http("POST", IAM_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded",
                                                 "Accept": "application/json"}, body, timeout=15)
    if status != 200:
        raise UpstreamError(f"IAM token exchange failed (HTTP {status}): {_snippet(data)}")
    payload = json.loads(data)
    _token_cache.update(token=payload["access_token"],
                        expires=float(payload.get("expiration", time.time() + 1200)))
    return _token_cache["token"]


def _auth() -> dict:
    return {"Authorization": f"Bearer {_iam_token()}"}


# ---------------------------------------------------------------------------
# Fleet
# ---------------------------------------------------------------------------

def _submit_tasks(batch_id: str, documents: list[dict]) -> None:
    """Add one task per document to the fleet batch <batch_id> (index = document number).

    The worker receives {"batch_id", "doc", "url" | "cos"} as argv[1].
    """
    url = (f"{CE_API_BASE_URL}/v2/projects/{CE_PROJECT_ID}/fleets/{FLEET_ID}"
           f"/add_tasks?version={ADD_TASKS_API_VERSION}")
    tasks = [{"idx": str(n), "args": [json.dumps({"batch_id": batch_id, "doc": n, **document})]}
             for n, document in enumerate(documents)]
    # batch_name sits on the top level. The API ignores unknown fields, so inside
    # tasks_specification it would silently land in batch "default".
    request = {"batch_name": batch_id, "tasks_specification": {"json": tasks}}
    status, body = _http("POST", url, {**_auth(), "Content-Type": "application/json",
                                       "Accept": "application/json"},
                         json.dumps(request).encode(), timeout=30)
    if not 200 <= status < 300:
        raise UpstreamError(f"CE add_tasks failed (HTTP {status}): {_snippet(body)}")


# ---------------------------------------------------------------------------
# COS (S3 API with the IAM token)
# ---------------------------------------------------------------------------

def _batch_prefix(batch_id: str) -> str:
    return f"{COS_PREFIX}/batches/{batch_id}/"


def _cos_url(key: str) -> str:
    return f"{COS_ENDPOINT}/{COS_BUCKET}/{urllib.parse.quote(key)}"


def _cos_get(key: str) -> bytes | None:
    """The object, or None if it does not exist."""
    status, body = _http("GET", _cos_url(key), _auth())
    if status == 200:
        return body
    if status == 404 and b"NoSuchBucket" not in body:
        return None
    raise UpstreamError(f"COS GET {key} failed (HTTP {status}): {_snippet(body)}")


def _cos_put(key: str, data: bytes, content_type: str) -> None:
    status, body = _http("PUT", _cos_url(key), {**_auth(), "Content-Type": content_type}, data)
    if not 200 <= status < 300:
        raise UpstreamError(f"COS PUT {key} failed (HTTP {status}): {_snippet(body)}")


def _cos_list(prefix: str) -> list[str]:
    """Object keys below prefix. One page (1000 keys) covers a batch of MAX_DOCUMENTS ≤ 330."""
    query = urllib.parse.urlencode({"list-type": "2", "prefix": prefix})
    status, body = _http("GET", f"{COS_ENDPOINT}/{COS_BUCKET}?{query}", _auth())
    if status != 200:
        raise UpstreamError(f"COS list {prefix} failed (HTTP {status}): {_snippet(body)}")
    return [el.text or "" for el in ET.fromstring(body).iter() if el.tag.endswith("Key")]


# ---------------------------------------------------------------------------
# Batch state
# ---------------------------------------------------------------------------

def _read_manifest(batch_id: str) -> dict | None:
    raw = _cos_get(_batch_prefix(batch_id) + "manifest.json")
    return json.loads(raw) if raw is not None else None


def _batch_view(batch_id: str, manifest: dict) -> dict:
    """Batch status from one listing: status.json = finished, document.md = converted."""
    prefix = _batch_prefix(batch_id)
    files = {key[len(prefix):] for key in _cos_list(prefix)}

    documents = []
    for n, source in enumerate(manifest["documents"]):
        entry = {"doc": n, **source}
        if f"{n}/status.json" not in files:
            entry["status"] = "pending"
        elif f"{n}/document.md" in files:
            entry.update(status="completed", result_url=f"/batches/{batch_id}/documents/{n}")
        else:
            raw = _cos_get(f"{prefix}{n}/status.json")
            entry.update(status="failed", error=json.loads(raw).get("error") if raw else None)
        documents.append(entry)

    counts = {s: sum(d["status"] == s for d in documents) for s in ("completed", "failed", "pending")}
    if counts["pending"]:
        status = "running"
    else:
        status = "completed_with_errors" if counts["failed"] else "completed"
    return {"batch_id": batch_id, "status": status, "created_at": manifest.get("created_at"),
            "total": len(documents), **counts, "documents": documents}


# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------

def _response(status: int, body, content_type: str = "application/json") -> dict:
    return {"statusCode": status, "headers": {"Content-Type": content_type}, "body": body}


def _error(status: int, message: str) -> dict:
    return _response(status, {"status": "error", "error": message})


def _missing_config() -> list[str]:
    required = {"CE_API_BASE_URL": CE_API_BASE_URL, "CE_PROJECT_ID": CE_PROJECT_ID,
                "FLEET_ID": FLEET_ID, "TRUSTED_PROFILE_NAME": TRUSTED_PROFILE_NAME,
                "COS_BUCKET": COS_BUCKET, "COS_ENDPOINT": COS_ENDPOINT, "COS_PREFIX": COS_PREFIX,
                "API_TOKEN": API_TOKEN}
    return [name for name, value in required.items() if not value]


def _authorized(params: dict) -> bool:
    headers = params.get("__ce_headers") or {}
    auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    if isinstance(auth, list):
        auth = auth[0] if auth else ""
    return hmac.compare_digest(str(auth).encode(), f"Bearer {API_TOKEN}".encode())


def _query(params: dict, name: str, default: str) -> str:
    """Query parameter; Code Engine passes it as a param and/or in the raw __ce_query."""
    value = params.get(name)
    if value is None:
        value = urllib.parse.parse_qs(str(params.get("__ce_query", ""))).get(name, [default])
    if isinstance(value, list):
        value = value[0] if value else default
    return str(value)


def _check_urls(urls) -> str | None:
    """Error message for an invalid documents_url, else None."""
    if not isinstance(urls, list):
        return "'documents_url' must be a list of https URLs"
    for i, url in enumerate(urls):
        if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
            return f"documents_url[{i}] must be a string of at most {MAX_URL_LENGTH} characters"
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return f"documents_url[{i}] must be an https URL"
    return None


def _check_keys(keys) -> str | None:
    """Error message for an invalid documents_cos, else None.

    The worker opens the keys as paths below <mount>/<COS_PREFIX>/uploads/, so they
    must not leave that folder.
    """
    if not isinstance(keys, list):
        return "'documents_cos' must be a list of keys below <COS_PREFIX>/uploads/"
    for i, key in enumerate(keys):
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
            return f"documents_cos[{i}] must be a non-empty string of at most {MAX_KEY_LENGTH} characters"
        if (any(seg in ("", ".", "..") for seg in key.split("/"))
                or "\\" in key or any(ord(c) < 32 or ord(c) == 127 for c in key)):
            return f"documents_cos[{i}] must be a relative key like 'folder/file.pdf'"
    return None


def _create_batch(params: dict) -> dict:
    urls, keys = params.get("documents_url"), params.get("documents_cos")
    if urls is None and keys is None:
        if params.get("__ce_body"):  # Code Engine passes bodies that are no JSON object raw
            return _error(400, "request body must be a JSON object (Content-Type: application/json)")
        return _error(400, "'documents_url' and/or 'documents_cos' is required")
    urls = [] if urls is None else urls
    keys = [] if keys is None else keys
    problem = _check_urls(urls) or _check_keys(keys)
    if problem:
        return _error(400, problem)
    total = len(urls) + len(keys)
    if total == 0:
        return _error(400, "at least one document is required")
    if total > MAX_DOCUMENTS:
        return _error(413, f"at most {MAX_DOCUMENTS} documents per batch")

    batch_id = f"b-{uuid.uuid4().hex}"
    documents = [{"url": u} for u in urls] + [{"cos": k} for k in keys]
    manifest = {"batch_id": batch_id, "documents": documents,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    # Manifest before the tasks, so that GET /batches/{id} knows the batch once they run.
    _cos_put(_batch_prefix(batch_id) + "manifest.json", json.dumps(manifest, indent=2).encode(),
             "application/json")
    _submit_tasks(batch_id, documents)
    print(f"[fn] batch {batch_id}: {len(urls)} URL(s), {len(keys)} COS document(s)", flush=True)
    return _response(202, {"batch_id": batch_id, "status": "running", "documents": total})


def _get_batch(batch_id: str) -> dict:
    manifest = _read_manifest(batch_id)
    if manifest is None:
        return _error(404, f"unknown batch {batch_id}")
    return _response(200, _batch_view(batch_id, manifest))


def _get_document(params: dict, batch_id: str, doc: int) -> dict:
    fmt = _query(params, "format", "md")
    if fmt not in FORMATS:
        return _error(400, "format must be 'md' or 'json'")
    prefix = f"{_batch_prefix(batch_id)}{doc}/"

    raw_status = _cos_get(prefix + "status.json")
    if raw_status is None:
        manifest = _read_manifest(batch_id)
        if manifest is None:
            return _error(404, f"unknown batch {batch_id}")
        if doc >= len(manifest["documents"]):
            return _error(404, f"batch {batch_id} has no document {doc}")
        return _response(404, {"batch_id": batch_id, "doc": doc, "status": "pending"})

    status = json.loads(raw_status)
    if status.get("status") != "completed":
        return _response(422, {"batch_id": batch_id, "doc": doc, "status": "failed",
                               "error": status.get("error")})
    filename, content_type = FORMATS[fmt]
    body = _cos_get(prefix + filename)
    if body is None:
        raise UpstreamError(f"{prefix}{filename} missing although status.json says completed")
    return _response(200, body.decode("utf-8"), content_type)


def _route(params: dict, method: str, parts: list[str]) -> dict:
    if not parts or parts[0] != "batches" or len(parts) not in (1, 2, 4):
        return _error(404, "not found; use POST /batches, GET /batches/{id} or GET /batches/{id}/documents/{n}")
    if len(parts) == 1:
        return _create_batch(params) if method == "POST" else _error(405, "use POST /batches")

    batch_id = parts[1]
    if not BATCH_ID_RE.match(batch_id):
        return _error(400, "invalid batch id")
    if method != "GET":
        return _error(405, "use GET")
    if len(parts) == 2:
        return _get_batch(batch_id)
    if parts[2] != "documents" or not DOC_RE.match(parts[3]):
        return _error(404, "not found; use GET /batches/{id}/documents/{n}")
    return _get_document(params, batch_id, int(parts[3]))


def main(params: dict) -> dict:
    started = time.monotonic()
    method = str(params.get("__ce_method", "")).upper()
    path = str(params.get("__ce_path", "")).strip("/")

    missing = _missing_config()
    if missing:
        return _error(500, f"missing configuration: {', '.join(missing)}")
    if not _authorized(params):
        return _error(401, "missing or invalid 'Authorization: Bearer <token>' header")
    try:
        return _route(params, method, path.split("/") if path else [])
    except UpstreamError as exc:
        print(f"[fn] {method} /{path}: {exc}", flush=True)
        return _error(502, str(exc))
    finally:
        print(f"[fn] {method} /{path} done in {time.monotonic() - started:.2f}s", flush=True)
