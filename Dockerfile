FROM python:3.12-slim
WORKDIR /app
COPY eos_sync.py catalog.py immich.py watch.py status.py dashboard.py ./
COPY web/ ./web/
ENTRYPOINT ["python", "-u", "/app/eos_sync.py"]
CMD ["--output", "/downloads"]
