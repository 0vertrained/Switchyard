"""What the workflow and its activities pass each other. Kept small: answers themselves stay
in the run's folder, so a run's history in Temporal holds counts and costs, not text."""

from __future__ import annotations

from dataclasses import dataclass, field

TASK_QUEUE = "switchyard-evals"
# Tries per call: after the last, the call is recorded as failed and the run goes on.
MAX_ATTEMPTS = 4


@dataclass
class RunSpec:
    run_id: str
    suite_path: str
    models: list[str]
    grader: str = "exact"
    judge_model: str = ""
    cap_usd: float = 1.0
    concurrency: int = 4


@dataclass
class ItemCall:
    run_id: str
    suite_path: str
    item_id: str
    model: str


@dataclass
class Answered:
    item_id: str
    model: str
    ok: bool
    cost_usd: float = 0.0
    error: str = ""
    cached: bool = False


@dataclass
class JudgeCall:
    run_id: str
    suite_path: str
    item_id: str
    model: str
    judge_model: str


@dataclass
class Judged:
    item_id: str
    model: str
    ok: bool
    score: int = 0
    cost_usd: float = 0.0
    error: str = ""


@dataclass
class Finish:
    spec: RunSpec
    spent_usd: float
    not_run: int
    stopped_at_cap: bool
    errors: list[str] = field(default_factory=list)
