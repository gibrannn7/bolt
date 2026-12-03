# Stage 1: Build static React + TypeScript + Vite production bundle
FROM node:22-alpine AS web-builder

WORKDIR /build
COPY dashboard/web/package.json dashboard/web/package-lock.json ./
RUN npm ci

COPY dashboard/web/ ./
RUN npm run build

# Stage 2: Minimal Python 3.12 read-only FastAPI runtime (ZERO Node.js at runtime)
FROM python:3.12-slim AS runtime

ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN pip install --no-cache-dir \
    "fastapi>=0.110.0,<1.0.0" \
    "uvicorn>=0.27.0,<1.0.0" \
    "websockets>=12.0,<15.0"

RUN groupadd --gid "${APP_GID}" boltuser \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin boltuser \
    && mkdir -p /app/dashboard/api /app/dashboard/web/dist /app/data \
    && chown -R "${APP_UID}:${APP_GID}" /app

COPY --chown=boltuser:boltuser dashboard/__init__.py /app/dashboard/__init__.py
COPY --chown=boltuser:boltuser dashboard/api/ /app/dashboard/api/
COPY --from=web-builder --chown=boltuser:boltuser /build/dist/ /app/dashboard/web/dist/

USER boltuser

EXPOSE 8080

CMD ["uvicorn", "dashboard.api.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--limit-concurrency", "64"]
