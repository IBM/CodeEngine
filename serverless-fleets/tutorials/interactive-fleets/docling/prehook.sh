#!/bin/bash
# ---------------------------------------------------------------------------
# Worker prehook — runs ONCE on every fleet worker after startup, before it
# takes tasks (passed by ./deploy as __CE_INTERNAL_HOOK_AFTER_STARTUP).
#
# Starts docling-serve as a local conversion service on port 5001. All task
# containers on this worker share it (http://host.containers.internal:5001),
# so the 2.3 GB image is pulled and the models are loaded once per worker,
# not once per document. Returns when the models are loaded (GET /ready).
#
# @…@ placeholders are filled in by ./deploy.
# ---------------------------------------------------------------------------
set -euo pipefail

IMAGE="@DOCLING_IMAGE@"
NAME=docling-serve

if podman ps --format '{{.Names}}' | grep -qx "${NAME}"; then
  echo "[prehook] ${NAME} is already running"
elif podman ps -a --format '{{.Names}}' | grep -qx "${NAME}"; then
  echo "[prehook] ${NAME} exists but is stopped — starting it"
  podman start "${NAME}"
else
  GPU_ARGS=()
  if nvidia-smi >/dev/null 2>&1; then
    echo "[prehook] NVIDIA GPU detected — enabling GPU passthrough"
    GPU_ARGS=(--device nvidia.com/gpu=all)
  fi
  echo "[prehook] pulling and starting ${IMAGE}"
  podman run -d --name "${NAME}" --restart always -p 5001:5001 \
    ${GPU_ARGS[@]+"${GPU_ARGS[@]}"} \
    -e DOCLING_SERVE_ENG_LOC_NUM_WORKERS="@DOCLING_WORKERS@" \
    -e DOCLING_NUM_THREADS="@DOCLING_THREADS@" \
    -e OMP_NUM_THREADS="@DOCLING_THREADS@" \
    -e DOCLING_SERVE_MAX_SYNC_WAIT="@DOCLING_MAX_SYNC_WAIT@" \
    "${IMAGE}"
fi

echo "[prehook] waiting until the models are loaded (GET /ready)"
for _ in $(seq 1 180); do
  if curl -sf http://localhost:5001/ready >/dev/null; then
    echo "[prehook] docling-serve is ready"
    exit 0
  fi
  sleep 5
done
echo "[prehook] ERROR: docling-serve not ready after 15 minutes" >&2
podman logs --tail 50 "${NAME}" >&2 || true
exit 1
