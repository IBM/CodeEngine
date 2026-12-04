"""
interactive-fleets dispatcher — Code Engine Function.

  POST /                 submit the JSON body as a fleet task, wait up to
                         `poll_timeout` seconds for the result
                         → 200 (completed/failed) or 202 (pending)
  GET  /result/{task_id} fetch a result → 200 (completed/failed) or 404 (pending/unknown)

Every response body uses the same envelope:
  {"task_id": ..., "status": "completed|failed|pending", "result"?: ..., "error"?: ...}

See README.md for the full contract between this function and the fleet worker.
Uses only the Python standard library.
"""

import hmac
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# ---------------------------------------------------------------------------
# Configuration (all set by ./deploy; CE_* are injected by Code Engine)
# ---------------------------------------------------------------------------

CE_API_BASE_URL      = os.environ.get("CE_API_BASE_URL", "").rstrip("/")
CE_PROJECT_ID        = os.environ.get("CE_PROJECT_ID", "")
FLEET_ID             = os.environ.get("FLEET_ID", "")
TRUSTED_PROFILE_NAME = os.environ.get("TRUSTED_PROFILE_NAME", "")
COS_BUCKET           = os.environ.get("COS_BUCKET", "")
COS_ENDPOINT         = os.environ.get("COS_ENDPOINT", "").rstrip("/")
COS_PREFIX           = os.environ.get("COS_PREFIX", "interactive-fleet-result").strip("/")
API_TOKEN            = os.environ.get("API_TOKEN", "")  # empty → endpoint is unauthenticated
CR_TOKEN_FILENAME    = os.environ.get(
    "CR_TOKEN_FILENAME",
    "/var/run/secrets/codeengine.cloud.ibm.com/compute-resource-token/token",
)
IAM_TOKEN_URL        = "https://iam.cloud.ibm.com/identity/token"
ADD_TASKS_API_VERSION = "2025-07-10"

POLL_INTERVAL   = float(os.environ.get("POLL_INTERVAL", "2"))
MAX_WAIT        = float(os.environ.get("MAX_WAIT", "45"))      # must stay below the function's maxexecutiontime
POLL_TIMEOUT    = min(float(os.environ.get("POLL_TIMEOUT", "30")), MAX_WAIT)
MAX_INPUT_BYTES = int(os.environ.get("MAX_INPUT_BYTES", str(64 * 1024)))

TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Keys in the request params that are not forwarded to the worker.
_CONTROL_KEYS = {"poll_timeout"}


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
# CE Fleet API + COS
# ---------------------------------------------------------------------------

def _submit_task(task_id: str, data: dict) -> None:
    """Add one task to the fleet. The worker receives json.dumps(data) as argv[1]."""
    url = (f"{CE_API_BASE_URL}/v2/projects/{CE_PROJECT_ID}/fleets/{FLEET_ID}"
           f"/add_tasks?version={ADD_TASKS_API_VERSION}")
    spec = {"tasks_specification": {"json": [{"idx": task_id, "args": [json.dumps(data)]}]}}
    status, body = _http("POST", url, {
        "Content-Type":  "application/json",
        "Accept":        "application/json",
        "Authorization": f"Bearer {_iam_token()}",
    }, json.dumps(spec).encode(), timeout=20)
    if not 200 <= status < 300:
        raise UpstreamError(f"CE add_tasks failed (HTTP {status}): {_snippet(body)}")


def _result_key(task_id: str) -> str:
    return f"{COS_PREFIX}/{task_id}.json"


def _read_result(task_id: str, timeout: float = 10) -> dict | None:
    """Return the worker's result document, or None if it does not exist (yet).

    Raises UpstreamError for anything that waiting will not fix
    (permissions, wrong bucket/endpoint, COS errors).
    """
    url = f"{COS_ENDPOINT}/{COS_BUCKET}/{urllib.parse.quote(_result_key(task_id))}"
    status, body = _http("GET", url, {"Authorization": f"Bearer {_iam_token()}"}, timeout=timeout)
    if status == 200:
        try:
            doc = json.loads(body)
        except ValueError:
            return None  # partially written / not yet complete — treat as pending
        return doc if isinstance(doc, dict) else None
    if status == 404 and b"NoSuchBucket" not in body:
        return None
    raise UpstreamError(f"COS GET {url} failed (HTTP {status}): {_snippet(body)}")


def _wait_for_result(task_id: str, deadline: float) -> dict | None:
    while True:
        remaining = deadline - time.monotonic()
        doc = _read_result(task_id, timeout=min(10, max(remaining, 1)))
        if doc is not None:
            return doc
        if time.monotonic() + POLL_INTERVAL >= deadline:
            return None
        time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------

def _response(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": body}


def _error(status: int, message: str) -> dict:
    return _response(status, {"status": "error", "error": message})


def _envelope(task_id: str, doc: dict | None) -> dict:
    if doc is None:
        return {"task_id": task_id, "status": "pending", "retrieve_path": f"/result/{task_id}"}
    return {"task_id": task_id, **{k: v for k, v in doc.items() if k != "task_id"}}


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


def _parse_poll_timeout(params: dict) -> float:
    """Return the effective wait time in seconds; raise ValueError for invalid input."""
    raw = params.get("poll_timeout", POLL_TIMEOUT)
    if isinstance(raw, bool):
        raise ValueError("poll_timeout must be a number")
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("poll_timeout must be a finite number >= 0")
    return min(value, MAX_WAIT)


def _handle_submit(params: dict, started: float) -> dict:
    data = {k: v for k, v in params.items() if not k.startswith("__ce_") and k not in _CONTROL_KEYS}
    if not data and params.get("__ce_body"):
        # Code Engine hands over non-JSON (or non-object) bodies raw in __ce_body.
        return _error(400, "request body must be a JSON object (Content-Type: application/json)")
    try:
        wait = _parse_poll_timeout(params)
    except (TypeError, ValueError) as exc:
        return _error(400, str(exc))

    task_id = str(uuid.uuid4())
    data["task_id"] = task_id
    if len(json.dumps(data).encode()) > MAX_INPUT_BYTES:
        return _error(413, f"input exceeds {MAX_INPUT_BYTES} bytes; store large inputs in COS and pass a reference")

    _submit_task(task_id, data)
    print(f"[fn] submitted task_id={task_id} wait={wait}s", flush=True)

    doc = _wait_for_result(task_id, started + wait) if wait > 0 else None
    return _response(202 if doc is None else 200, _envelope(task_id, doc))


def _handle_retrieve(task_id: str) -> dict:
    if not TASK_ID_RE.match(task_id):
        return _error(400, "invalid task_id")
    doc = _read_result(task_id)
    if doc is None:
        body = _envelope(task_id, None)
        body["status"] = "pending_or_unknown"
        body["hint"] = ("use the task_id returned by POST / (shown as 'Task index' in "
                        "'ibmcloud ce fleet task list'), not the Code Engine task 'ID'")
        return _response(404, body)
    return _response(200, _envelope(task_id, doc))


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
        if path == "":
            if method != "POST":
                return _error(405, "use POST / to submit a task")
            return _handle_submit(params, started)
        if path.startswith("result/"):
            if method != "GET":
                return _error(405, "use GET /result/{task_id}")
            return _handle_retrieve(path[len("result/"):])
        return _error(404, "not found; use POST / or GET /result/{task_id}")
    except UpstreamError as exc:
        print(f"[fn] {method} /{path} upstream error: {exc}", flush=True)
        return _error(502, str(exc))
    finally:
        print(f"[fn] {method} /{path} done in {time.monotonic() - started:.2f}s", flush=True)
