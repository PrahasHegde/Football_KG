# Production image: built UI + prebuilt DuckDB, so starting the container only opens files.
#   docker build -t football-kg . && docker run -p 8000:8000 -e PORT=8000 --env-file .env football-kg
# Works as-is on Render (runtime: docker, see render.yaml) and Google Cloud Run (see DEPLOY.md).

# ---- 1. frontend
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# ---- 2. app
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY football_kg.gpickle ./
COPY data_extra/ data_extra/
COPY server/ server/
COPY deploy/ deploy/
# Build the DB here, not at startup: it takes ~600 MB of RAM (more than a 512 MB instance has) and
# would otherwise be repeated on every cold start, since these hosts' disks are wiped on restart.
RUN python -m server.build_db
COPY --from=web /web/dist web/dist/

# Run as a non-root user; the media cache (app_data/) must stay writable.
RUN useradd -m -u 1000 app && chown -R app /app
USER app

# Render sets $PORT to 10000, Cloud Run to 8080.
CMD ["sh", "-c", "exec uvicorn server.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 75"]
