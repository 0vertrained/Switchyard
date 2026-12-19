# The Switchyard gateway. Build from the repository root:
#   docker build -f gateway/Dockerfile -t switchyard-gateway .
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so code changes do not reinstall them.
COPY pyproject.toml uv.lock README.md ./
COPY gateway/pyproject.toml gateway/pyproject.toml
COPY tools/fake_provider/pyproject.toml tools/fake_provider/pyproject.toml
COPY evals/pyproject.toml evals/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-workspace --package switchyard-gateway
COPY gateway/src gateway/src
RUN uv sync --frozen --no-dev --no-editable --package switchyard-gateway

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 switchyard \
    && mkdir -p /data/request-logs && chown switchyard /data/request-logs
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY config config
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    SWITCHYARD_REQUEST_LOG_DIR=/data/request-logs
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]
CMD ["switchyard-gateway"]
