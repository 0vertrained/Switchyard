"""The BigQuery loader against a stand-in client: the calls it makes and what it sends.

This is as far as the BigQuery path is tested without a Google Cloud project; see
docs/warehouse.md for what to check the first time it runs against a real one.
"""

from __future__ import annotations

import io
from datetime import datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import request, write_log

pytest.importorskip("google.cloud.bigquery")

from switchyard_warehouse.load import BigQueryWarehouse, load_all


class FakeJob:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def result(self):
        return self.rows


class FakeTable:
    def __init__(self, table):
        self.table_id = table.table_id
        self.schema = list(table.schema)
        self.time_partitioning = table.time_partitioning


class FakeClient:
    def __init__(self):
        self.datasets, self.tables, self.queries, self.loads = [], {}, [], []

    def create_dataset(self, dataset, exists_ok):
        self.datasets.append((dataset.dataset_id, dataset.location, exists_ok))

    def create_table(self, table, exists_ok):
        self.tables.setdefault(table.table_id, FakeTable(table))

    def get_table(self, table_id):
        return self.tables[table_id.rsplit(".", 1)[1]]

    def update_table(self, table, fields):
        self.tables[table.table_id].schema = table.schema

    def query(self, sql, job_config=None):
        params = [
            (p.name, p.type_, p.value) for p in (job_config.query_parameters if job_config else [])
        ]
        self.queries.append((sql, params))
        return FakeJob()

    def load_table_from_file(self, buffer, table_id, job_config):
        self.loads.append((table_id, pq.read_table(io.BytesIO(buffer.read())), job_config))
        return FakeJob()

    def close(self):
        pass


def test_loads_into_bigquery(folders):
    logs, evals, _ = folders
    write_log(logs, [request(1), request(2)], "a")
    client = FakeClient()
    w = BigQueryWarehouse("example-project", client=client, location="EU")

    report = load_all(w, logs, evals, datetime(2026, 12, 20, 12, 0))

    assert report.requests == 2
    assert client.datasets == [("switchyard_raw", "EU", True)]
    assert set(client.tables) == {"requests", "eval_results", "eval_runs", "grades"}
    assert client.tables["requests"].time_partitioning.field == "ts"
    assert "`example-project.switchyard_raw.requests`" in client.queries[0][0]

    ((table_id, sent, config),) = client.loads
    assert table_id == "example-project.switchyard_raw.requests"
    assert config.write_disposition == "WRITE_APPEND"
    # Sent as UTC instants, so BigQuery reads TIMESTAMP and not a zoneless DATETIME.
    assert sent.schema.field("ts").type == pa.timestamp("us", tz="UTC")
    assert sent.column("ts")[0].as_py() == request(1)["ts"]


def test_deletes_with_a_parameter_and_adds_new_columns():
    client = FakeClient()
    w = BigQueryWarehouse("example-project", client=client)
    w.ensure_tables()
    client.tables["requests"].schema = client.tables["requests"].schema[:5]

    w.ensure_tables()
    w.delete(w_table("eval_runs"), "run_id", "run'; DROP TABLE x; --")

    assert len(client.tables["requests"].schema) > 5
    sql, params = client.queries[-1]
    assert sql.endswith("WHERE run_id = @value")
    assert params == [("value", "STRING", "run'; DROP TABLE x; --")]


def w_table(name):
    from switchyard_warehouse.schema import TABLES

    return next(t for t in TABLES if t.name == name)


def test_every_model_compiles_for_bigquery(tmp_path, monkeypatch):
    """dbt renders every model for BigQuery with a made-up key; compiling sends no query."""
    import json

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from switchyard_warehouse import cli

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    made_up = tmp_path / "key.json"
    made_up.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "example-project",
                "private_key_id": "0",
                "private_key": pem,
                "client_email": "nobody@example-project.iam.gserviceaccount.com",
                "client_id": "0",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(made_up))
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_TARGET", "bigquery")
    monkeypatch.setenv("SWITCHYARD_BQ_PROJECT", "example-project")
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DBT_WORK", str(tmp_path / "dbt"))

    assert cli.main(["build", "--dbt-command", "compile", "--no-populate-cache"]) == 0

    compiled = tmp_path / "dbt" / "target" / "compiled" / "switchyard" / "models" / "marts"
    task_daily = (compiled / "task_daily.sql").read_text()
    assert "approx_quantiles(" in task_daily and "[safe_offset(50)]" in task_daily
    assert "`example-project`.`switchyard_marts`.`fct_requests`" in task_daily
    assert len(list(compiled.glob("*.sql"))) == 11
