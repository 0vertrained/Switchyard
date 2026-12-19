# The fake model provider used by the local stack and the drills.
#   docker build -f tools/fake_provider/Dockerfile -t switchyard-fake-provider .
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY gateway/pyproject.toml gateway/pyproject.toml
COPY tools/fake_provider/pyproject.toml tools/fake_provider/pyproject.toml
COPY evals/pyproject.toml evals/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-workspace --package switchyard-fake-provider
COPY tools/fake_provider/src tools/fake_provider/src
RUN uv sync --frozen --no-dev --no-editable --package switchyard-fake-provider

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 fake
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
EXPOSE 9000
HEALTHCHECK --interval=5s --timeout=3s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/healthz', timeout=2)"]
CMD ["switchyard-fake-provider"]
