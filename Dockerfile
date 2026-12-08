# Sarvam Paper Lab — single image serving the API and the static frontend.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LOG_FORMAT=json

# Trust X-Forwarded-For / X-Forwarded-Proto from the hosting platform's proxy, so rate
# limits see each client's real IP and the app knows the request was HTTPS (needed for
# HSTS). Read by uvicorn's --proxy-headers. Safe because only the platform's proxy can
# reach the container; if it is ever exposed directly, set this to the proxy's IP.
ENV FORWARDED_ALLOW_IPS="*"

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt

# Bake the RAG embedding model (bge-small, ~130 MB ONNX) into the image so the app never
# downloads it at runtime.
ENV FASTEMBED_CACHE_PATH=/app/models
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/app/models')" \
 && chmod -R a+rX /app/models

COPY backend/ backend/
COPY frontend/ frontend/

# Run as an unprivileged user; data/ holds the SQLite file when DATABASE_URL is unset.
RUN useradd --create-home --uid 10001 app && mkdir -p data && chown app:app data
USER app

WORKDIR /app/backend
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2)"

# Migrations run in the app's startup hook (migrate.upgrade_to_head()).
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
