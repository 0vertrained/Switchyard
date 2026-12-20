# Switchyard's warehouse loader and dbt models. Build from this folder:
#   docker build -t switchyard-warehouse warehouse
#   docker build --build-arg TARGET=bigquery -t switchyard-warehouse warehouse
# Google's client libraries, about 275 MB, come in only for the BigQuery target.
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
ARG TARGET=duckdb
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project $([ "$TARGET" = bigquery ] && echo --extra bigquery)
COPY src src
RUN uv sync --frozen --no-dev --no-editable $([ "$TARGET" = bigquery ] && echo --extra bigquery)

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 switchyard && mkdir -p /data/warehouse && chown switchyard /data/warehouse
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY dbt dbt
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DO_NOT_TRACK=1 \
    SWITCHYARD_WAREHOUSE_DBT=/app/dbt \
    SWITCHYARD_WAREHOUSE_LOGS=/data/request-logs \
    SWITCHYARD_WAREHOUSE_EVALS=/data/evals \
    SWITCHYARD_WAREHOUSE_DUCKDB=/data/warehouse/switchyard.duckdb
USER 10001
ENTRYPOINT ["switchyard-warehouse"]
CMD ["run"]
