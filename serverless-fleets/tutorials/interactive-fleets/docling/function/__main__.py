"""
interactive-docling — Code Engine Function (Python standard library only).

  POST /tasks[?format=md|json]            multipart/form-data, PDF in the field "file"
  GET  /tasks/{task_id}[?format=md|json]

Both answer the same: 200 with the Markdown (default) or DoclingDocument JSON, or 202
{"task_id"} while the conversion runs. Responses about a task carry the header
Content-Location: /tasks/{task_id}.

POST writes the PDF to COS and adds one fleet task. Both wait for the result as long as
the function's time limit allows. In COS (mounted at /data in the tasks):

  <COS_PREFIX>/input/<task_id>/<name>.pdf
  <COS_PREFIX>/output/<task_id>/output.md, output.json, docling.log, status
"""

import base64
import binascii
import email.parser
import email.policy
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
COS_PREFIX           = os.environ.get("COS_PREFIX", "interactive-docling").strip("/")
API_TOKEN            = os.environ.get("API_TOKEN", "")
MAX_EXECUTION_TIME   = float(os.environ.get("MAX_EXECUTION_TIME", "120"))
CR_TOKEN_FILENAME    = "/var/run/secrets/codeengine.cloud.ibm.com/compute-resource-token/token"
REQUIRED_CONFIG      = ("CE_API_BASE_URL", "CE_PROJECT_ID", "FLEET_ID", "TRUSTED_PROFILE_NAME",
                        "COS_BUCKET", "COS_ENDPOINT", "API_TOKEN")

WAIT_MARGIN   = 15  # seconds of the time limit kept for returning the result
POLL_INTERVAL = 2
TASK_ID_RE    = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
FORMATS       = {"md": ("output.md", "text/markdown; charset=utf-8"),
                 "json": ("output.json", "application/json")}

# The fleet task: the docling CLI of the fleet image converts the PDF in $1 (input folder)
# into $2 (output folder), renames the results to output.md / output.json and writes
# "completed" or "failed" to status, last.
TASK_SCRIPT = ('mkdir -p "$2" && cd "$2" || exit 1; '
               'docling --to md --to json --image-export-mode placeholder --num-threads "${NUM_THREADS:-4}" '
               '--output . "$1"/*.pdf > docling.log 2>&1; '
               'for f in *.md *.json; do [ -f "$f" ] && mv "$f" "output.${f##*.}"; done; '
               'if [ -s output.md ]; then echo completed; else echo failed; fi > status')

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


def _cos_url(key: str) -> str:
    return f"{COS_ENDPOINT}/{COS_BUCKET}/{urllib.parse.quote(f'{COS_PREFIX}/{key}')}"


def _cos_get(key: str) -> bytes | None:
    """The object below <COS_PREFIX>/, None if it does not exist."""
    status, body = _http("GET", _cos_url(key), _auth())
    if status == 404 and b"NoSuchBucket" not in body:
        return None
    _check(status, body, f"COS GET {key}")
    return body


def _cos_exists(folder: str) -> bool:
    """Whether any object lies below <COS_PREFIX>/<folder>/."""
    query = urllib.parse.urlencode({"list-type": "2", "max-keys": "1", "prefix": f"{COS_PREFIX}/{folder}/"})
    status, body = _http("GET", f"{COS_ENDPOINT}/{COS_BUCKET}?{query}", _auth())
    _check(status, body, f"COS list {folder}")
    return b"<Key>" in body


def _cos_put(key: str, data: bytes) -> None:
    status, body = _http("PUT", _cos_url(key), {**_auth(), "Content-Type": "application/pdf"}, data, 30)
    _check(status, body, f"COS PUT {key}")


def _add_task(task_id: str) -> None:
    url = f"{CE_API_BASE_URL}/v2/projects/{CE_PROJECT_ID}/fleets/{FLEET_ID}/add_tasks?version=2025-07-10"
    task = {"idx": task_id, "cmds": ["sh", "-c"],
            "args": [TASK_SCRIPT, "sh", f"/data/input/{task_id}", f"/data/output/{task_id}"]}
    spec = {"tasks_specification": {"json": [task]}}
    status, body = _http("POST", url, {**_auth(), "Content-Type": "application/json"},
                         json.dumps(spec).encode(), 20)
    _check(status, body, "CE add_tasks")


# ── Request ──────────────────────────────────────────────────────────────────

def _header(params: dict, name: str) -> str:
    value = next((v for k, v in (params.get("__ce_headers") or {}).items() if k.lower() == name), "")
    return str(value[0] if isinstance(value, list) and value else value or "")


def _format(params: dict) -> str:
    value = params.get("format") or urllib.parse.parse_qs(str(params.get("__ce_query", ""))).get("format")
    value = (value[0] if isinstance(value, list) else value) or "md"
    if value not in FORMATS:
        raise InputError("format must be 'md' or 'json'")
    return value


def _uploaded_pdf(params: dict) -> tuple[str, bytes]:
    """(file name, PDF) from the multipart field "file". Code Engine passes the body in
    __ce_body, base64 encoded for binary content."""
    content_type = _header(params, "content-type")
    if not content_type.lower().startswith("multipart/form-data"):
        raise InputError("send the PDF as multipart/form-data field 'file': curl -F file=@document.pdf")
    body = params.get("__ce_body") or ""
    try:
        body = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        body = body.encode("utf-8", "surrogateescape")
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    for part in message.iter_parts() if message.is_multipart() else ():
        if part.get_param("name", header="content-disposition") == "file":
            pdf = part.get_payload(decode=True) or b""
            if not pdf.startswith(b"%PDF-"):
                raise InputError("field 'file' is no PDF")
            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(part.get_filename() or ""))
            stem = re.sub(r"\.pdf$", "", stem, flags=re.IGNORECASE).strip("._")[:100] or "document"
            return f"{stem}.pdf", pdf
    raise InputError("multipart/form-data field 'file' is missing")


# ── Response ─────────────────────────────────────────────────────────────────

def _response(status: int, body, task_id: str = "", content_type: str = "application/json") -> dict:
    headers = {"Content-Type": content_type}
    if task_id:
        headers["Content-Location"] = f"/tasks/{task_id}"
    return {"statusCode": status, "headers": headers, "body": body}


def _error(status: int, message: str, task_id: str = "") -> dict:
    return _response(status, {"error": message, **({"task_id": task_id} if task_id else {})}, task_id)


def _result(task_id: str, fmt: str) -> dict | None:
    """200 with the document, 400 if the conversion failed, None while it runs."""
    status = _cos_get(f"output/{task_id}/status")
    if status is None:
        return None
    if status.strip() != b"completed":
        log = (_cos_get(f"output/{task_id}/docling.log") or b"")[-500:].decode("utf-8", "replace")
        return _error(400, f"conversion failed: {log.strip()}", task_id)
    filename, content_type = FORMATS[fmt]
    document = _cos_get(f"output/{task_id}/{filename}")
    if document is None:
        raise UpstreamError(f"output/{task_id}/{filename} missing although the task completed")
    return _response(200, document.decode("utf-8"), task_id, content_type)


def _wait(task_id: str, fmt: str, deadline: float) -> dict:
    """The result, or 202 if it is not there before the deadline."""
    while (result := _result(task_id, fmt)) is None:
        if time.monotonic() + POLL_INTERVAL >= deadline:
            return _response(202, {"task_id": task_id}, task_id)
        time.sleep(POLL_INTERVAL)
    return result


def _post(params: dict, fmt: str, deadline: float) -> dict:
    name, pdf = _uploaded_pdf(params)
    task_id = str(uuid.uuid4())
    _cos_put(f"input/{task_id}/{name}", pdf)
    _add_task(task_id)
    print(f"[fn] task {task_id}: {name}, {len(pdf)} bytes", flush=True)
    return _wait(task_id, fmt, deadline)


def _get(task_id: str, fmt: str, deadline: float) -> dict:
    if not TASK_ID_RE.match(task_id):
        raise InputError("invalid task id")
    if not _cos_exists(f"input/{task_id}"):
        return _error(404, f"unknown task {task_id}")
    return _wait(task_id, fmt, deadline)


def main(params: dict) -> dict:
    started = time.monotonic()
    method = str(params.get("__ce_method", "")).upper()
    path = str(params.get("__ce_path", "")).strip("/")
    parts = path.split("/")

    missing = [name for name in REQUIRED_CONFIG if not globals()[name]]
    if missing:
        return _error(502, f"function misconfigured, missing: {', '.join(missing)}")
    if not hmac.compare_digest(_header(params, "authorization").encode(), f"Bearer {API_TOKEN}".encode()):
        return _error(401, "missing or invalid 'Authorization: Bearer <token>' header")
    if parts[0] != "tasks" or len(parts) > 2:
        return _error(404, "not found; use POST /tasks or GET /tasks/{task_id}")
    if (method, len(parts)) not in (("POST", 1), ("GET", 2)):
        return _error(405, "use POST /tasks or GET /tasks/{task_id}")
    try:
        fmt = _format(params)
        deadline = started + MAX_EXECUTION_TIME - WAIT_MARGIN
        if method == "POST":
            return _post(params, fmt, deadline)
        return _get(parts[1], fmt, deadline)
    except InputError as exc:
        return _error(400, str(exc))
    except UpstreamError as exc:
        print(f"[fn] {method} /{path}: {exc}", flush=True)
        return _error(502, str(exc))
    finally:
        print(f"[fn] {method} /{path} done in {time.monotonic() - started:.2f}s", flush=True)
