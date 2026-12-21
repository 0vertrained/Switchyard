from __future__ import annotations

from datetime import datetime

import pyarrow as pa
import pytest
from conftest import LOG_SCHEMA, request, result, write_grades, write_log, write_run
from switchyard_warehouse.load import DuckDBWarehouse, load_all
from switchyard_warehouse.schema import EVAL_RUNS, TABLES

NOW = datetime(2026, 12, 20, 12, 0)


def count(w: DuckDBWarehouse, table: str) -> int:
    return w.query(f'SELECT count(*) FROM "switchyard_raw"."{table}"')[0][0]


def test_each_request_log_file_is_loaded_once(folders):
    logs, evals, db = folders
    write_log(logs, [request(1), request(2)], "a")
    write_log(logs, [request(3)], "b")
    w = DuckDBWarehouse(db)

    first = load_all(w, logs, evals, NOW)
    again = load_all(w, logs, evals, NOW)
    write_log(logs, [request(4), request(5)], "c")
    later = load_all(w, logs, evals, NOW)

    assert (first.files, first.requests) == (2, 3)
    assert (again.files, again.requests) == (0, 0)
    assert (later.files, later.requests) == (1, 2)
    assert count(w, "requests") == 5


def test_a_file_being_written_is_not_loaded(folders):
    logs, evals, db = folders
    path = write_log(logs, [request(1)], "a")
    path.rename(path.with_suffix(".parquet.tmp"))  # the gateway writes to .tmp, then renames
    w = DuckDBWarehouse(db)
    assert load_all(w, logs, evals, NOW).files == 0


def test_older_files_without_the_newer_columns_load_with_them_empty(folders):
    logs, evals, db = folders
    old = pa.schema([f for f in LOG_SCHEMA if f.name not in ("session", "batch_id")])
    write_log(logs, [request(1)], "old", schema=old)
    write_log(logs, [request(2, batch_id="batch_1")], "new")
    w = DuckDBWarehouse(db)
    load_all(w, logs, evals, NOW)

    rows = w.query('SELECT request_id, session, batch_id FROM "switchyard_raw".requests ORDER BY 1')
    assert rows == [("req-001", None, None), ("req-002", "run-1", "batch_1")]


def test_times_are_kept_as_utc(folders):
    logs, evals, db = folders
    row = request(1)
    write_log(logs, [row], "a")
    w = DuckDBWarehouse(db)
    load_all(w, logs, evals, NOW)
    (ts,) = w.query('SELECT ts FROM "switchyard_raw".requests')[0]
    assert ts == row["ts"].replace(tzinfo=None)  # 21:00 UTC, whatever this machine's zone


def test_no_answer_reference_reason_or_note_reaches_the_warehouse(folders):
    logs, evals, db = folders
    write_run(evals, "ensemble-1-run-a", "claude-sonnet-5-5", [result("req-001", "recorded")])
    write_grades(evals, "ensemble-1", [("req-001", 4, "2026-12-20T10:00:00+00:00")])
    w = DuckDBWarehouse(db)
    load_all(w, logs, evals, NOW)

    for table in TABLES:
        columns = [name for name, _ in table.columns]
        assert not {"answer", "reference", "judge_reason", "note"} & set(columns)
        for row in w.query(f'SELECT * FROM "switchyard_raw"."{table.name}"'):
            assert not any("SECRET" in str(value) for value in row)
    assert count(w, "eval_results") == 1 and count(w, "grades") == 1


def test_a_run_done_again_under_the_same_id_replaces_the_one_before(folders):
    logs, evals, db = folders
    write_run(
        evals, "run-a", "claude-sonnet-5-5", [result("x", "recorded"), result("y", "recorded")]
    )
    write_run(evals, "run-b", "claude-opus-5-5", [result("x", "recorded")])
    w = DuckDBWarehouse(db)
    first = load_all(w, logs, evals, NOW)

    write_run(evals, "run-a", "claude-sonnet-5-5", [result("z", "recorded", judge_score=2)])
    second = load_all(w, logs, evals, NOW)

    assert (first.runs, first.results) == (2, 3)
    assert (second.runs, second.results, second.unchanged_runs) == (1, 1, ["run-b"])
    assert w.query(
        'SELECT run_id, item_id, judge_score FROM "switchyard_raw".eval_results ORDER BY 1, 2'
    ) == [("run-a", "z", 2), ("run-b", "x", 5)]
    assert count(w, "eval_runs") == 2


def test_an_unfinished_run_waits(folders):
    logs, evals, db = folders
    folder = write_run(evals, "run-a", "claude-sonnet-5-5", [result("x", "recorded")])
    (folder / "summary.json").unlink()  # written last, when the run finishes
    w = DuckDBWarehouse(db)
    assert load_all(w, logs, evals, NOW).runs == 0


def test_a_load_cut_short_is_done_over_next_time(folders, monkeypatch):
    logs, evals, db = folders
    write_run(
        evals, "run-a", "claude-sonnet-5-5", [result("x", "recorded"), result("y", "recorded")]
    )
    w = DuckDBWarehouse(db)
    real = w.append

    def fail_on_the_marker(table, rows):
        if table is EVAL_RUNS:
            raise RuntimeError("the machine went away")
        real(table, rows)

    monkeypatch.setattr(w, "append", fail_on_the_marker)
    with pytest.raises(RuntimeError):
        load_all(w, logs, evals, NOW)
    monkeypatch.setattr(w, "append", real)
    report = load_all(w, logs, evals, NOW)

    assert report.runs == 1
    assert count(w, "eval_results") == 2
    assert count(w, "eval_runs") == 1


def test_grades_are_reloaded_when_the_file_changes(folders):
    logs, evals, db = folders
    path = write_grades(evals, "ensemble-1", [("a", 4, "2026-12-20T10:00:00+00:00")])
    w = DuckDBWarehouse(db)
    load_all(w, logs, evals, NOW)
    assert load_all(w, logs, evals, NOW).grade_files == 0

    with path.open("a") as f:
        f.write('{"id": "a", "score": null, "note": "skip", "graded_at": "2026-12-20T11:00:00Z"}\n')
    report = load_all(w, logs, evals, NOW)

    assert (report.grade_files, report.grades) == (1, 2)
    assert w.query('SELECT item_id, score, line FROM "switchyard_raw".grades ORDER BY line') == [
        ("a", 4, 1),
        ("a", None, 2),
    ]


def test_a_newer_loader_adds_its_columns_to_older_tables(folders):
    logs, evals, db = folders
    w = DuckDBWarehouse(db)
    w.conn.execute('CREATE SCHEMA "switchyard_raw"')
    w.conn.execute('CREATE TABLE "switchyard_raw".requests (request_id VARCHAR, _file VARCHAR)')
    write_log(logs, [request(1)], "a")
    load_all(w, logs, evals, NOW)
    assert w.query('SELECT request_id, batch_id FROM "switchyard_raw".requests') == [
        ("req-001", "")
    ]


def test_a_reader_waits_for_another_process_to_let_the_file_go(tmp_path):
    import subprocess
    import sys
    import time

    path = tmp_path / "w.duckdb"
    DuckDBWarehouse(path).close()
    # Another process holds the file for two seconds, as the hourly load would.
    holder = subprocess.Popen(  # noqa: S603 - this Python, fixed arguments
        [
            sys.executable,
            "-c",
            f"import duckdb, time; c = duckdb.connect({str(path)!r}); "
            "print('held', flush=True); time.sleep(2); c.close()",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "held"
    started = time.monotonic()
    w = DuckDBWarehouse(path, read_only=True, wait_seconds=30)
    waited = time.monotonic() - started
    w.close()
    holder.wait()
    assert 1.0 < waited < 15, "it waited for the other process, then opened the file"


def test_a_reader_gives_up_with_a_reason_when_the_file_stays_held(tmp_path):
    import subprocess
    import sys

    path = tmp_path / "w.duckdb"
    DuckDBWarehouse(path).close()
    holder = subprocess.Popen(  # noqa: S603 - this Python, fixed arguments
        [
            sys.executable,
            "-c",
            f"import duckdb, time; c = duckdb.connect({str(path)!r}); "
            "print('held', flush=True); time.sleep(10)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(SystemExit, match="in use by another process"):
            DuckDBWarehouse(path, read_only=True, wait_seconds=1)
    finally:
        holder.kill()


def test_run_on_a_schedule_runs_again_and_says_how_each_went(folders, monkeypatch, capsys):
    from switchyard_warehouse import cli

    logs, evals, db = folders
    write_log(logs, [request(1)], "a")
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_TARGET", "duckdb")
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DUCKDB", str(db))
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_LOGS", str(logs))
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_EVALS", str(evals))
    monkeypatch.setenv("SWITCHYARD_WAREHOUSE_DATASET", "switchyard")
    assert cli.main(["run", "--every", "0.01", "--times", "2"]) == 0
    out = capsys.readouterr().out
    assert out.count("UTC: done in") == 2
