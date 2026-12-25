# AI-OS V2 — Production / Cloud Container (Docker, Render, Railway)
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /uvx /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    GATEWAY_HOST=0.0.0.0 \
    PORT=8000 \
    AI_OS_SANDBOX_MODE=restricted \
    AI_OS_ALLOW_UNRESTRICTED_EXECUTION=false \
    AI_OS_PERSISTENT_MEMORY_ENABLED=true \
    AI_OS_RUNTIME_DATA_DIR=/app/runtime_data \
    AI_OS_RATE_LIMIT_RPM=60 \
    AI_OS_MAX_INFERENCE_CONCURRENCY=1 \
    AI_OS_MAX_AGENT_CONCURRENCY=1

WORKDIR /app

# Create non-root runtime user
RUN groupadd --gid 1000 aios \
    && useradd --uid 1000 --gid aios --shell /bin/sh --create-home aios

# Install strictly locked Gateway runtime dependencies from gateway/uv.lock (no dev deps)
COPY gateway/pyproject.toml gateway/uv.lock /app/gateway/
RUN uv sync --project /app/gateway --frozen --no-dev --no-install-project

# Copy application code & built-in verified skills (never secrets or local runtime data)
COPY gateway /app/gateway
COPY services/common /app/services/common
COPY skills /app/skills

# Prepare isolated workspace and external runtime_data directories owned by non-root user
RUN mkdir -p /app/runtime_data \
        /app/workspace/projects \
        /app/workspace/temp \
        /app/workspace/uploads \
        /app/workspace/downloads \
        /app/workspace/outputs \
        /app/workspace/logs \
    && chown -R aios:aios /app \
    && chmod 700 /app/runtime_data

USER aios

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=3)" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --app-dir /app/gateway --host 0.0.0.0 --port ${PORT:-8000}"]
