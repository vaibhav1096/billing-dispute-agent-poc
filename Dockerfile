# Production zero-idle-cost container for billing-dispute-agent-poc (Cloud Run)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_DEV=1 \
    PORT=8080 \
    SESSION_DB_PATH=/tmp/adk_sessions.db \
    SESSION_BACKEND=bigquery \
    ENABLE_EXPLICIT_CONTEXT_CACHE=false \
    ENABLE_CLOUD_DLP=true \
    ENABLE_ASYNC_MEMORY=true \
    REQUIRE_BILLING_API_TOKEN=true \
    ENABLE_CLOUD_TRACE=true

WORKDIR /app

# Install uv for fast, lockfile-reproducible dependency installation
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy runtime application, Layer 2 policy corpus, sample PDFs, and Pareto scorecard
COPY app/ ./app/
COPY data/ ./data/
COPY evals/results/pareto_comparison.json ./evals/results/pareto_comparison.json

# Run as non-root user for Cloud Run container hardening
RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

CMD ["sh", "-c", "exec .venv/bin/uvicorn app.server:fastapi_app --host 0.0.0.0 --port ${PORT:-8080}"]
