# One image for the orchestrator and the four gRPC services (docker-compose.yml picks the command).
FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.14-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# tesseract: OCR of scanned PDF pages for the index; DejaVu: the font for PDF exports and edits
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py ./
COPY backend/ backend/
COPY services/ services/
COPY agentic_rag_proto/ agentic_rag_proto/
COPY protos/ protos/
COPY scripts/ scripts/
COPY --from=web /web/dist frontend/dist
# writable folders for the non-root user: logs, each service's data, the orchestrator's document files
# uid 1000: hosts that start the container as user 1000 instead of root (Hugging Face Spaces) then run as `app` too,
# so the folders below are already theirs. Default data paths, the same as render.yaml's, for hosts without a blueprint.
ENV SERVICES_DATA_DIR=/data/services LIBRARY_DATA_DIR=/data/library DATABASE_PATH=/data/orchestrator/app.db \
    QDRANT_PATH=/data/orchestrator/qdrant LOG_DIR=/data/logs
RUN useradd --system --uid 1000 --create-home --home-dir /home/app app \
    && mkdir -p /app/logs /data/services /data/library /data/orchestrator /data/logs \
    && chown -R app /app/logs /data /home/app \
    && sed -i 's/\r$//' scripts/docker-entrypoint.sh && chmod +x scripts/docker-entrypoint.sh
# Starts as root only to give the data folders (a Render disk is mounted root-owned) to `app`, then runs as `app`.
ENTRYPOINT ["scripts/docker-entrypoint.sh"]
EXPOSE 8000
# Default: the whole backend in one container (the 4 services on localhost + the orchestrator on $PORT), as Render
# runs it. docker-compose gives each container its own command instead.
CMD ["sh", "-c", "exec python scripts/run_all.py --host 0.0.0.0 --port ${PORT:-8000}"]
