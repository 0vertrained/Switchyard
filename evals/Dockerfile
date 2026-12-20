# Switchyard's eval worker and command line. Build from the repository root:
#   docker build -f evals/Dockerfile -t switchyard-evals .
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY gateway/pyproject.toml gateway/pyproject.toml
COPY tools/fake_provider/pyproject.toml tools/fake_provider/pyproject.toml
COPY evals/pyproject.toml evals/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-workspace --package switchyard-evals
COPY gateway/src gateway/src
COPY evals/src evals/src
RUN uv sync --frozen --no-dev --no-editable --package switchyard-evals

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 switchyard && mkdir -p /data/evals && chown switchyard /data/evals
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY evals/suites suites
# The routing configs, for scoring the gateway's policies offline.
COPY config config
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    SWITCHYARD_EVALS_RESULTS=/data/evals
USER 10001
CMD ["switchyard-evals", "worker"]
