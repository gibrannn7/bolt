# ==============================================================================
# Stage 1: Builder — Compile C extensions and build isolated /opt/venv
# ==============================================================================
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
COPY pyproject.toml README.md main.py ./
COPY src/ ./src/

RUN pip install --upgrade pip setuptools wheel && \
    pip install ".[venues]"

# ==============================================================================
# Stage 2: Runtime — Lean production image running as parameterized non-root user
# ==============================================================================
FROM python:3.12-slim AS runtime

ARG APP_UID=1000
ARG APP_GID=1000

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC \
    PYTHONPATH="/app"

RUN groupadd -g ${APP_GID} -r boltuser && \
    useradd -u ${APP_UID} -r -g boltuser -d /app -s /sbin/nologin boltuser && \
    mkdir -p /app/data /app/reports /app/logs

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY pyproject.toml README.md main.py ./
COPY src/ ./src/
COPY scripts/ ./scripts/

RUN chown -R boltuser:boltuser /app && \
    chmod -R 775 /app/data /app/reports /app/logs

USER boltuser

CMD ["python", "main.py"]
