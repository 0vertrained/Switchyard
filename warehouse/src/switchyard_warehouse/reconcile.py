"""Checking the warehouse against the gateway's ledger, day by day.

The ledger (Postgres) and the request log (Parquet) are written side by side for every
request, so they should agree on how many requests each day had and what they cost. They can
part in a few known ways: the log buffers about a minute of requests before it writes them,
so the newest are not in the warehouse yet; a gateway that stops without flushing loses that
minute from the log; a ledger write that fails is retried, then given up. The check covers
requests up to a few minutes before the last load and reports any day that differs, with
some of the request ids on each side to look up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

# Requests newer than this, before the last load, may not have been written to the log yet.
SETTLING = timedelta(minutes=5)
# Costs are summed from floats on one side and numeric(16, 8) on the other.
TOLERANCE_USD = 1e-6


@dataclass(frozen=True)
class DayTotals:
    requests: int
    cost_usd: float


@dataclass
class DayDifference:
    day: date
    ledger: DayTotals
    warehouse: DayTotals
    only_in_ledger: list[str] = field(default_factory=list)
    only_in_warehouse: list[str] = field(default_factory=list)


@dataclass
class Reconciliation:
    before: datetime
    days: int
    requests: int
    cost_usd: float
    differences: list[DayDifference]

    @property
    def ok(self) -> bool:
        return not self.differences

    def __str__(self) -> str:
        head = (
            f"Requests before {self.before:%Y-%m-%d %H:%M} UTC: {self.requests} over "
            f"{self.days} days, ${self.cost_usd:.4f} in the ledger."
        )
        if self.ok:
            return head + " The warehouse agrees on every day."
        lines = [head, f"{len(self.differences)} days differ:"]
        for d in self.differences:
            lines.append(
                f"  {d.day}  ledger {d.ledger.requests} requests ${d.ledger.cost_usd:.6f}, "
                f"warehouse {d.warehouse.requests} requests ${d.warehouse.cost_usd:.6f}"
            )
            if d.only_in_ledger:
                lines.append(f"    only in the ledger: {', '.join(d.only_in_ledger)}")
            if d.only_in_warehouse:
                lines.append(f"    only in the warehouse: {', '.join(d.only_in_warehouse)}")
        return "\n".join(lines)


Totals = dict[date, DayTotals]
Ids = Callable[[date], set[str]]


def reconcile(
    before: datetime,
    ledger: Totals,
    warehouse: Totals,
    ledger_ids: Ids,
    warehouse_ids: Ids,
    examples: int = 5,
) -> Reconciliation:
    differences = []
    for day in sorted(set(ledger) | set(warehouse)):
        a = ledger.get(day, DayTotals(0, 0.0))
        b = warehouse.get(day, DayTotals(0, 0.0))
        if a.requests == b.requests and abs(a.cost_usd - b.cost_usd) <= TOLERANCE_USD:
            continue
        here, there = ledger_ids(day), warehouse_ids(day)
        differences.append(
            DayDifference(
                day,
                a,
                b,
                only_in_ledger=sorted(here - there)[:examples],
                only_in_warehouse=sorted(there - here)[:examples],
            )
        )
    return Reconciliation(
        before=before,
        days=len(ledger),
        requests=sum(t.requests for t in ledger.values()),
        cost_usd=sum(t.cost_usd for t in ledger.values()),
        differences=differences,
    )


class Ledger:
    """The gateway's Postgres ledger, read only."""

    def __init__(self, database_url: str) -> None:
        self.url = database_url

    async def totals(self, before: datetime) -> Totals:
        rows = await self._fetch(
            "SELECT day, count(*) AS requests, coalesce(sum(cost_usd), 0)::float8 AS cost "
            "FROM requests WHERE ts < $1 GROUP BY day",
            before,
        )
        return {row["day"]: DayTotals(row["requests"], row["cost"]) for row in rows}

    async def ids(self, day: date, before: datetime) -> set[str]:
        rows = await self._fetch(
            "SELECT request_id FROM requests WHERE day = $1 AND ts < $2", day, before
        )
        return {row["request_id"] for row in rows}

    async def _fetch(self, sql: str, *args: object) -> list:
        import asyncpg

        conn = await asyncpg.connect(self.url, timeout=10)
        try:
            async with conn.transaction(readonly=True):
                return await conn.fetch(sql, *args)
        finally:
            await conn.close()
