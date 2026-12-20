"""Suites: the inputs a run sends to each model, and what a good answer is.

A suite is a Parquet or JSON Lines file with one item per row:

    id          a name for the item, unique in the suite
    messages    the chat messages to send, as a list of {"role", "content"}, or a JSON string of one
    reference   the right answer, or the right label; empty when only a judge can grade it
    task        optional: what the item is for, such as ensemble.reviewer.review
    answer      optional: an answer already given, such as the one in production, which the
                model name "recorded" stands for in a run, to grade it without asking again
    answered_by optional: the model that gave that answer, when a suite is replayed from a run

A plain "prompt" column can stand in for messages: it becomes one user message.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq


@dataclass(frozen=True)
class Item:
    id: str
    messages: list[dict[str, str]]
    reference: str = ""
    task: str = ""
    answer: str = ""
    answered_by: str = ""


@dataclass
class Suite:
    name: str
    items: list[Item] = field(default_factory=list)

    def by_id(self) -> dict[str, Item]:
        return {item.id: item for item in self.items}


def _item(row: dict[str, Any], number: int) -> Item:
    messages = row.get("messages")
    if isinstance(messages, str):
        messages = json.loads(messages)
    if not messages:
        prompt = row.get("prompt")
        if not prompt:
            raise ValueError(f"item {number} has neither messages nor a prompt")
        messages = [{"role": "user", "content": str(prompt)}]
    return Item(
        id=str(row.get("id") or number),
        messages=[{"role": str(m["role"]), "content": str(m["content"])} for m in messages],
        reference=str(row.get("reference") or ""),
        task=str(row.get("task") or ""),
        answer=str(row.get("answer") or ""),
        answered_by=str(row.get("answered_by") or ""),
    )


def load_suite(path: str | Path) -> Suite:
    path = Path(path)
    if path.suffix == ".parquet":
        rows = pq.read_table(path).to_pylist()
    elif path.suffix in (".jsonl", ".ndjson"):
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    else:
        raise ValueError(f"a suite is a .parquet or .jsonl file, not {path.name}")
    items = [_item(row, number) for number, row in enumerate(rows, start=1)]
    ids = [item.id for item in items]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path.name} has two items with the same id")
    return Suite(name=path.stem, items=items)


def save_suite(suite: Suite, path: str | Path) -> Path:
    """Write a suite as Parquet."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(
        {
            "id": [i.id for i in suite.items],
            "messages": [json.dumps(i.messages) for i in suite.items],
            "reference": [i.reference for i in suite.items],
            "task": [i.task for i in suite.items],
            "answer": [i.answer for i in suite.items],
            "answered_by": [i.answered_by for i in suite.items],
        }
    )
    pq.write_table(table, path)
    return path
