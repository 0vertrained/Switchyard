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
    # Judge through the provider's batch API: half the price, answered within hours, not
    # seconds. Only for judges whose provider has one (Anthropic's, at the gateway).
    batch: bool = False
    # How long the workflow waits between asking whether a batch has ended.
    poll_seconds: float = 60.0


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
class JudgeBatchCall:
    """Every answer of a run to be judged in batches: [item_id, model] pairs."""

    run_id: str
    suite_path: str
    judge_model: str
    pairs: list[list[str]]
    # What is left under the run's cap. A batch is sent only if its worst case fits.
    room_usd: float


@dataclass
class JudgeBatch:
    """One batch at the gateway, and what each of its requests is: [custom_id, item_id,
    model]."""

    run_id: str
    suite_path: str
    judge_model: str
    batch_id: str
    items: list[list[str]]
    estimate_usd: float = 0.0


@dataclass
class JudgingSent:
    batches: list[JudgeBatch]
    # Judgments already made by an earlier try of the run, and ones that could not be sent.
    judged: list[Judged] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class Collected:
    done: bool  # False while the batch is still running
    judged: list[Judged] = field(default_factory=list)


@dataclass
class Finish:
    spec: RunSpec
    spent_usd: float
    not_run: int
    stopped_at_cap: bool
    errors: list[str] = field(default_factory=list)
