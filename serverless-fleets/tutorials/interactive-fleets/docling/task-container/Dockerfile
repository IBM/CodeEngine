# Fleet task image — interactive-docling task (thin client, ~20 MB).
# Docling itself does NOT run here: the worker prehook (../prehook.sh) starts
# docling-serve once per worker; this task only downloads the document, sends it
# to http://host.containers.internal:5001 and writes the results to the COS mount.
#
# Distroless Python 3 (Debian 12, Python 3.11): no shell, minimal attack surface.
# Runs as root on purpose: the fleet's COS mount (/data/results) must be writable.
FROM gcr.io/distroless/python3-debian12:latest

COPY entrypoint.py /app/entrypoint.py

ENTRYPOINT ["/usr/bin/python3", "/app/entrypoint.py"]
