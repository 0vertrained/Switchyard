"""What there is to load, read from the folders the gateway and the eval engine write.

request logs   <logs>/date=YYYY-MM-DD/hour=HH/<replica>-<stamp>-<id>.parquet
               written once each, atomically (a .tmp file renamed), never changed
eval runs      <evals>/<run_id>/results.parquet and summary.json, once the run finishes;
               a run done again under the same id rewrites both
hand grades    <evals>/grades/<suite>.jsonl, one line per grade, the latest one counting
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq


def request_logs(root: Path) -> list[tuple[str, Path]]:
    """Every finished request-log file, by its path under the root, oldest first."""
    if not root.is_dir():
        return []
    found = [(p.relative_to(root).as_posix(), p) for p in root.glob("date=*/hour=*/*.parquet")]
    return sorted(found)


@dataclass(frozen=True)
class EvalRun:
    run_id: str
    results_path: Path
    summary: dict[str, Any]
    fingerprint: str
    finished_at: datetime

    def results(self) -> pa.Table:
        return pq.read_table(self.results_path)


def _fingerprint(*paths: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def eval_runs(root: Path) -> Iterator[EvalRun]:
    """Every finished run: one with both its results and its summary written."""
    if not root.is_dir():
        return
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        results, summary = folder / "results.parquet", folder / "summary.json"
        if not (results.is_file() and summary.is_file()):
            continue
        finished = datetime.fromtimestamp(summary.stat().st_mtime, UTC).replace(tzinfo=None)
        yield EvalRun(
            run_id=folder.name,
            results_path=results,
            summary=json.loads(summary.read_text()),
            fingerprint=_fingerprint(results, summary),
            finished_at=finished,
        )


@dataclass(frozen=True)
class GradeFile:
    suite: str
    rows: list[dict[str, Any]]
    fingerprint: str


def grade_files(root: Path) -> Iterator[GradeFile]:
    folder = root / "grades"
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.jsonl")):
        rows = []
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if not line.strip():
                continue
            grade = json.loads(line)
            # Only what a grade is: the note, free text, stays in the file.
            rows.append(
                {
                    "item_id": str(grade["id"]),
                    # None is an answer skipped as not judgeable, and still replaces
                    # an earlier grade of it.
                    "score": None if grade.get("score") is None else int(grade["score"]),
                    "graded_at": _timestamp(grade.get("graded_at")),
                    "line": number,  # a later line grades the same answer again
                }
            )
        yield GradeFile(path.stem, rows, _fingerprint(path))


def _timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment
