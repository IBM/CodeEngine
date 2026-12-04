# Fleet task: a thin client for the worker's docling-serve (see ../prehook.sh).
# Distroless Python (Debian 12, Python 3.11), no shell. Runs as root, because the
# COS mount /data/results must be writable.
FROM gcr.io/distroless/python3-debian12:latest

COPY entrypoint.py /app/entrypoint.py

ENTRYPOINT ["/usr/bin/python3", "/app/entrypoint.py"]
