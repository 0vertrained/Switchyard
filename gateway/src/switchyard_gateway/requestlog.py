"""Writes request records to Parquet files, partitioned by date and hour.

These files are what the warehouse loads (Phase 4). They hold the same metadata as the
ledger and never any prompt or response text. Files are written off the event loop and
named per replica, so replicas never write to the same file.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import asdict
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .records import RequestRecord, utcnow

log = logging.getLogger(__name__)

SCHEMA = pa.schema(
    [
        ("request_id", pa.string()),
        ("ts", pa.timestamp("us", tz="UTC")),
        ("key_id", pa.string()),
        ("team", pa.string()),
        ("task", pa.string()),
        ("session", pa.string()),
        ("route", pa.string()),
        ("provider", pa.string()),
        ("model", pa.string()),
        ("status", pa.int32()),
        ("outcome", pa.string()),
        ("stream", pa.bool_()),
        ("input_tokens", pa.int64()),
        ("output_tokens", pa.int64()),
        ("usage_estimated", pa.bool_()),
        ("cost_usd", pa.float64()),
        ("latency_ms", pa.float64()),
        ("ttft_ms", pa.float64()),
        ("upstream_ms", pa.float64()),
        ("overhead_ms", pa.float64()),
        ("cache_hit", pa.bool_()),
        ("fallbacks", pa.int32()),
        ("policy_version", pa.string()),
        ("prompt_hash", pa.string()),
        ("error_type", pa.string()),
        ("replica_id", pa.string()),
        ("batch_id", pa.string()),
        ("arm", pa.string()),
        ("policy", pa.string()),
        ("planned", pa.string()),
        ("shadow_policy", pa.string()),
        ("shadow_target", pa.string()),
        ("shadow_cost_usd", pa.float64()),
    ]
)


def _write(directory: Path, replica_id: str, records: list[RequestRecord]) -> list[Path]:
    by_partition: dict[tuple[str, str], list[RequestRecord]] = {}
    for record in records:
        key = (record.ts.strftime("%Y-%m-%d"), record.ts.strftime("%H"))
        by_partition.setdefault(key, []).append(record)
    written = []
    stamp = utcnow().strftime("%Y%m%dT%H%M%S")
    for (day, hour), rows in by_partition.items():
        folder = directory / f"date={day}" / f"hour={hour}"
        folder.mkdir(parents=True, exist_ok=True)
        table = pa.Table.from_pylist([asdict(r) for r in rows], schema=SCHEMA)
        path = folder / f"{replica_id}-{stamp}-{uuid.uuid4().hex[:8]}.parquet"
        tmp = path.with_suffix(".parquet.tmp")
        pq.write_table(table, tmp, compression="zstd")
        tmp.rename(path)
        written.append(path)
    return written


class RequestLog:
    def __init__(self, directory: Path, replica_id: str, max_buffer: int = 200_000):
        self.directory = directory
        self.replica_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in replica_id)
        self._buffer: list[RequestRecord] = []
        self._max = max_buffer
        self._lock = asyncio.Lock()

    def record(self, record: RequestRecord) -> None:
        if len(self._buffer) < self._max:
            self._buffer.append(record)

    async def flush(self) -> list[Path]:
        async with self._lock:
            if not self._buffer:
                return []
            records, self._buffer = self._buffer, []
            try:
                return await asyncio.to_thread(_write, self.directory, self.replica_id, records)
            except Exception:
                self._buffer[:0] = records
                raise

    async def run(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.flush()
            except Exception:
                log.exception("request log flush failed, will retry")
