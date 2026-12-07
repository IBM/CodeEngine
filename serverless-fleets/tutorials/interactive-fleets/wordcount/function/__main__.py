"""
interactive-wordcount — Code Engine Function (Python standard library only).

  POST /tasks             JSON object, passed to the fleet task
  GET  /tasks/{task_id}

Both answer the same: 200 with the task's result, or 202 {"task_id"} while it runs.
Responses about a task carry the header Content-Location: /tasks/{task_id}.

POST adds one fleet task. Both wait for the result as long as the function's time limit
allows. The task writes its result to COS as <COS_PREFIX>/<task_id>.json.
"""

import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Set by ./deploy; CE_* are injected by Code Engine.
CE_API_BASE_URL      = os.environ.get("CE_API_BASE_URL", "").rstrip("/")
CE_PROJECT_ID        = os.environ.get("CE_PROJECT_ID", "")
FLEET_ID             = os.environ.get("FLEET_ID", "")
TRUSTED_PROFILE_NAME = os.environ.get("TRUSTED_PROFILE_NAME", "")
COS_BUCKET           = os.environ.get("COS_BUCKET", "")
COS_ENDPOINT         = os.environ.get("COS_ENDPOINT", "").rstrip("/")
COS_PREFIX           = os.environ.get("COS_PREFIX", "interactive-wordcount").strip("/")
API_TOKEN            = os.environ.get("API_TOKEN", "")
MAX_EXECUTION_TIME   = float(os.environ.get("MAX_EXECUTION_TIME", "120"))
CR_TOKEN_FILENAME    = "/var/run/secrets/codeengine.cloud.ibm.com/compute-resource-token/token"
REQUIRED_CONFIG      = ("CE_API_BASE_URL", "CE_PROJECT_ID", "FLEET_ID", "TRUSTED_PROFILE_NAME",
                        "COS_BUCKET", "COS_ENDPOINT", "API_TOKEN")

WAIT_MARGIN     = 15  # seconds of the time limit kept for returning the result
POLL_INTERVAL   = 2
MAX_INPUT_BYTES = 64 * 1024
TASK_ID_RE      = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

# Status codes: 200, 202, 400, 401, 404, 405 and 502. Code Engine itself answers 409,
# 413, 414, 416, 422, 424, 429, 431, 500, 502, 503, 507 and 299; only 502 is shared,
# with the same meaning.


class UpstreamError(Exception):
    """IAM, the Code Engine API or COS failed (→ 502)."""


class InputError(Exception):
    """The request is unusable (→ 400)."""


# ── IBM Cloud ────────────────────────────────────────────────────────────────

def _http(method: str, url: str, headers: dict, body: bytes | None = None, timeout: float = 10):
    """(status, body); UpstreamError on network errors."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise UpstreamError(f"{method} {url} failed: {exc}") from exc


def _check(status: int, body: bytes, what: str) -> None:
    if not 200 <= status < 300:
        raise UpstreamError(f"{what} failed (HTTP {status}): {body[:300].decode('utf-8', 'replace')}")


_token = {"value": "", "expires": 0.0}


def _auth() -> dict:
    """Authorization header with the trusted profile's IAM token (cached)."""
    if time.time() > _token["expires"] - 300:
        try:
            with open(CR_TOKEN_FILENAME, encoding="utf-8") as fh:
                cr_token = fh.read().strip()
        except OSError as exc:
            raise UpstreamError(f"compute resource token not readable: {exc}") from exc
        form = urllib.parse.urlencode({"grant_type": "urn:ibm:params:oauth:grant-type:cr-token",
                                       "cr_token": cr_token, "profile_name": TRUSTED_PROFILE_NAME})
        status, body = _http("POST", "https://iam.cloud.ibm.com/identity/token",
                             {"Content-Type": "application/x-www-form-urlencoded"}, form.encode(), 15)
        _check(status, body, "IAM token exchange")
        payload = json.loads(body)
        _token.update(value=payload["access_token"], expires=float(payload["expiration"]))
    return {"Authorization": f"Bearer {_token['value']}"}


def _read_result(task_id: str) -> dict | None:
    """The task's result from COS, None while it runs (or for an unknown task)."""
    key = urllib.parse.quote(f"{COS_PREFIX}/{task_id}.json")
    status, body = _http("GET", f"{COS_ENDPOINT}/{COS_BUCKET}/{key}", _auth())
    if status == 404 and b"NoSuchBucket" not in body:
        return None
    _check(status, body, f"COS GET {key}")
    try:
        return json.loads(body)
    except ValueError:
        return None  # still being written


def _add_task(task_id: str, data: dict) -> None:
    """One fleet task; the worker gets the input plus task_id as JSON in argv[1]."""
    url = f"{CE_API_BASE_URL}/v2/projects/{CE_PROJECT_ID}/fleets/{FLEET_ID}/add_tasks?version=2025-07-10"
    task = {"idx": task_id, "args": [json.dumps({**data, "task_id": task_id})]}
    spec = {"tasks_specification": {"json": [task]}}
    status, body = _http("POST", url, {**_auth(), "Content-Type": "application/json"},
                         json.dumps(spec).encode(), 20)
    _check(status, body, "CE add_tasks")


# ── Request and response ─────────────────────────────────────────────────────

def _header(params: dict, name: str) -> str:
    value = next((v for k, v in (params.get("__ce_headers") or {}).items() if k.lower() == name), "")
    return str(value[0] if isinstance(value, list) and value else value or "")


def _input(params: dict) -> dict:
    """The JSON body; Code Engine passes its fields as params and other bodies in __ce_body."""
    data = {k: v for k, v in params.items() if not k.startswith("__ce_")}
    if not data:
        raise InputError("send a non-empty JSON object (Content-Type: application/json)")
    if len(json.dumps(data)) > MAX_INPUT_BYTES:
        raise InputError(f"input larger than {MAX_INPUT_BYTES} bytes")
    return data


def _response(status: int, body: dict, task_id: str = "") -> dict:
    headers = {"Content-Type": "application/json"}
    if task_id:
        headers["Content-Location"] = f"/tasks/{task_id}"
    return {"statusCode": status, "headers": headers, "body": body}


def _answer(task_id: str, result: dict | None) -> dict:
    """200 with the result, 400 if the task failed, 202 while it runs."""
    if result is None:
        return _response(202, {"task_id": task_id}, task_id)
    if result.get("status") != "completed":
        return _response(400, {"error": f"task failed: {result.get('error')}", "task_id": task_id}, task_id)
    return _response(200, result, task_id)


def _wait(task_id: str, deadline: float) -> dict:
    """The answer once the result is there, or 202 at the deadline."""
    while (result := _read_result(task_id)) is None and time.monotonic() + POLL_INTERVAL < deadline:
        time.sleep(POLL_INTERVAL)
    return _answer(task_id, result)


def _post(params: dict, deadline: float) -> dict:
    data = _input(params)
    task_id = str(uuid.uuid4())
    _add_task(task_id, data)
    print(f"[fn] task {task_id} added", flush=True)
    return _wait(task_id, deadline)


def _get(task_id: str, deadline: float) -> dict:
    if not TASK_ID_RE.match(task_id):
        raise InputError("invalid task id")
    return _wait(task_id, deadline)


def main(params: dict) -> dict:
    started = time.monotonic()
    method = str(params.get("__ce_method", "")).upper()
    path = str(params.get("__ce_path", "")).strip("/")
    parts = path.split("/")

    missing = [name for name in REQUIRED_CONFIG if not globals()[name]]
    if missing:
        return _response(502, {"error": f"function misconfigured, missing: {', '.join(missing)}"})
    if not hmac.compare_digest(_header(params, "authorization").encode(), f"Bearer {API_TOKEN}".encode()):
        return _response(401, {"error": "missing or invalid 'Authorization: Bearer <token>' header"})
    if parts[0] != "tasks" or len(parts) > 2:
        return _response(404, {"error": "not found; use POST /tasks or GET /tasks/{task_id}"})
    if (method, len(parts)) not in (("POST", 1), ("GET", 2)):
        return _response(405, {"error": "use POST /tasks or GET /tasks/{task_id}"})
    try:
        deadline = started + MAX_EXECUTION_TIME - WAIT_MARGIN
        if method == "POST":
            return _post(params, deadline)
        return _get(parts[1], deadline)
    except InputError as exc:
        return _response(400, {"error": str(exc)})
    except UpstreamError as exc:
        print(f"[fn] {method} /{path}: {exc}", flush=True)
        return _response(502, {"error": str(exc)})
    finally:
        print(f"[fn] {method} /{path} done in {time.monotonic() - started:.2f}s", flush=True)
