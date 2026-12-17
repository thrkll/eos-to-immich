FROM python:3.12-slim
WORKDIR /app
COPY eos_sync.py catalog.py config.py immich.py watch.py status.py dashboard.py setup_flow.py mdns.py ./
COPY web/ ./web/
ENTRYPOINT ["python", "-u", "/app/eos_sync.py"]
# Default: watch mode with the setup and status page on this computer's LAN address
# (port 8765, also announced as eos-to-immich.local). Needs --network host.
CMD ["--watch", "--data-dir", "/data", "--output", "/downloads", "--dashboard-port", "8765", "--dashboard-bind", "auto"]
