#!/usr/bin/env python3
"""
Fleet task — interactive-wordcount.

Input : argv[1] = text; CE_TASK_INDEX (set by Code Engine) = task_id
Output: ${RESULTS_DIR}/${COS_PREFIX}/${task_id}.json  (RESULTS_DIR is the COS mount)
          {"task_id", "status": "completed", "result": {"word_count", "char_count"},
           "finished_at", "processing_node"}
"""

import datetime
import json
import os
import re
import socket
import sys
from pathlib import Path

RESULTS_DIR = os.environ.get("RESULTS_DIR", "/data/results")
COS_PREFIX = os.environ.get("COS_PREFIX", "interactive-wordcount").strip("/")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def main(argv: list[str]) -> int:
    task_id = os.environ.get("CE_TASK_INDEX", "")
    if len(argv) != 2 or not TASK_ID_RE.match(task_id):
        print(f"[task] ERROR: usage: entrypoint.py <text> with CE_TASK_INDEX set, got {argv[1:]!r}, "
              f"CE_TASK_INDEX={task_id!r}", file=sys.stderr)
        return 2
    text = argv[1]
    doc = {"task_id": task_id, "status": "completed",
           "result": {"word_count": len(text.split()), "char_count": len(text)},
           "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
           "processing_node": socket.gethostname()}

    # Write to a temporary file and rename it, so the function never reads half a result.
    out_dir = Path(RESULTS_DIR) / COS_PREFIX
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = out_dir / f".{task_id}.json.tmp"
    tmp_file.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    os.replace(tmp_file, out_dir / f"{task_id}.json")
    print(f"[task] {task_id}: {doc['result']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
