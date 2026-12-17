FROM python:3.12-slim
WORKDIR /app
COPY eos_sync.py catalog.py compat.py config.py immich.py watch.py status.py dashboard.py setup_flow.py mdns.py ./
COPY web/ ./web/
ENTRYPOINT ["python", "-u", "/app/eos_sync.py"]
# Default: watch mode with the setup and status page on this computer's LAN address
# (port 80, or 8765 if that is taken; also announced as eos-to-immich.local). Needs
# --network host. Starts as root only to open port 80, then runs as the owner of /data.
CMD ["--watch", "--data-dir", "/data", "--output", "/downloads", "--dashboard-port", "80", "--dashboard-bind", "auto"]
