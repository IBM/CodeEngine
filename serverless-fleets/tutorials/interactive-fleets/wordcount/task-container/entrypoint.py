#!/usr/bin/env python3
"""
Fleet task worker — interactive-fleets sample.

Input : argv[1] = JSON object produced by the function; contains "task_id".
Output: ${RESULTS_DIR}/${COS_PREFIX}/${task_id}.json  (RESULTS_DIR is the COS mount)
          {"task_id", "status": "completed", "result": {...}, "finished_at", "processing_node"}
        or on error
          {"task_id", "status": "failed", "error": "...", "finished_at", "processing_node"}

Replace `process()` with your own workload; everything else is plumbing.
"""

import datetime
import json
import os
import re
import socket
import sys
from pathlib import Path

RESULTS_DIR = os.environ.get("RESULTS_DIR", "/data/results")
COS_PREFIX = os.environ.get("COS_PREFIX", "interactive-fleet-result").strip("/")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def process(data: dict) -> dict:
    """Business logic. Receives the caller's input (without task_id), returns the result."""
    all_text = " ".join(str(v) for v in data.values())
    return {
        "word_count": len(all_text.split()),
        "char_count": len(all_text),
        "reversed_keys": list(reversed(list(data))),
        "summary": f"Enriched {len(data)} field(s) from input.",
    }


def log(msg: str) -> None:
    print(f"[task] {msg}", file=sys.stderr, flush=True)


def write_result(task_id: str, doc: dict) -> Path:
    out_dir = Path(RESULTS_DIR) / COS_PREFIX
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{task_id}.json"
    tmp_file = out_dir / f".{task_id}.json.tmp"
    content = json.dumps(doc, indent=2)
    tmp_file.write_text(content, encoding="utf-8")
    try:
        os.replace(tmp_file, out_file)  # publish atomically where the mount supports it
    except OSError as exc:
        log(f"WARN: rename not supported on mount ({exc}); writing in place")
        out_file.write_text(content, encoding="utf-8")
        tmp_file.unlink(missing_ok=True)
    return out_file


def main(argv: list[str]) -> int:
    try:
        data = json.loads(argv[1])
    except (IndexError, ValueError) as exc:
        log(f"ERROR: argv[1] must be a JSON object: {exc}")
        return 2
    task_id = str(data.pop("task_id", "")) if isinstance(data, dict) else ""
    if not TASK_ID_RE.match(task_id):
        log(f"ERROR: missing or invalid task_id {task_id!r}")
        return 2  # nowhere safe to write a result

    log(f"processing task_id={task_id} ({len(argv[1])} bytes input)")
    doc: dict = {"task_id": task_id}
    try:
        doc.update(status="completed", result=process(data))
    except Exception as exc:  # noqa: BLE001 — every failure must reach the caller
        log(f"ERROR: processing failed: {exc!r}")
        doc.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    doc["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    doc["processing_node"] = socket.gethostname()

    out_file = write_result(task_id, doc)
    log(f"wrote {out_file} status={doc['status']}")
    # Exit 0 even for status=failed: the failure is reported to the caller and a
    # fleet retry would only repeat it. Crashes (OOM, mount errors) still exit != 0
    # and are retried by the fleet (--retrylimit).
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
