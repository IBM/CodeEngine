# Fleet task image — interactive-fleets worker.
# Distroless Python 3 (Debian 12, Python 3.11): no shell, minimal attack surface.
# Runs as root on purpose: the fleet's COS mount (/data/results) must be writable.
FROM gcr.io/distroless/python3-debian12:latest

COPY entrypoint.py /app/entrypoint.py

ENTRYPOINT ["/usr/bin/python3", "/app/entrypoint.py"]
