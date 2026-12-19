"""The regression gate: a run beside a baseline, and the CLI that keeps baselines and gates runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from switchyard_evals.cli import main
from switchyard_evals.gate import FAIL, PASS, UNSURE, GateError, Limits, compare
from switchyard_evals.report import write_results


def row(
    item: int,
    model: str = "m",
    score: float | None = 1.0,
    *,
    status: str = "answered",
    cost: float = 0.001,
    run: str = "run",
    suite: str = "smoke",
    grader: str = "exact",
) -> dict[str, Any]:
    return {
        "run_id": run,
        "suite": suite,
        "item_id": f"q{item}",
        "model": model,
        "status": status,
        "answer": "",
        "reference": "",
        "grader": grader,
        "score": score if status == "answered" else None,
        "passed": bool(score) and status == "answered",
        "judge_score": None,
        "judge_reason": "",
        "cost_usd": cost if status == "answered" else 0.0,
        "judge_cost_usd": 0.0,
        "input_tokens": 10,
        "output_tokens": 2,
        "latency_ms": 5.0,
        "answered_by": model,
        "error": "" if status == "answered" else "HTTP 503",
    }


def scores(pattern: list[float], model: str = "m", **kw: Any) -> list[dict[str, Any]]:
    return [row(n, model, s, **kw) for n, s in enumerate(pattern)]


EIGHTY = [1.0] * 16 + [0.0] * 4  # 80% right on twenty items


def test_the_same_scores_pass() -> None:
    result = compare(scores(EIGHTY, run="a"), scores(EIGHTY, run="b"))
    assert result["verdict"] == PASS
    model = result["models"][0]
    assert model["items"] == 20 and model["change"] == 0
    assert result["baseline_run"] == "a" and result["run"] == "b"


def test_a_real_drop_fails() -> None:
    worse = [1.0] * 8 + [0.0] * 12  # the same items, eight of the right answers now wrong
    result = compare(scores(EIGHTY), scores(worse))
    model = result["models"][0]
    assert result["verdict"] == FAIL
    assert model["change"] == pytest.approx(-0.4)
    assert model["change_ci95"][1] < 0
    assert "score fell by 0.400" in model["reasons"][0]


def test_a_drop_within_the_tolerance_passes() -> None:
    one_worse = [1.0] * 15 + [0.0] * 5  # one item in twenty: a fall of 0.05, not more
    assert compare(scores(EIGHTY), scores(one_worse))["verdict"] == PASS


def test_a_drop_chance_could_explain_passes() -> None:
    # Two items swap from right to wrong and one from wrong to right: past the tolerance on
    # average, but the interval of the change reaches above zero.
    base = [1.0, 1.0, 0.0] + [1.0] * 7
    new = [0.0, 0.0, 1.0] + [1.0] * 7
    result = compare(scores(base), scores(new), Limits(min_items=5))
    model = result["models"][0]
    assert model["change"] == pytest.approx(-0.1)
    assert model["change_ci95"][1] >= 0
    assert result["verdict"] == PASS


def test_an_improvement_is_marked() -> None:
    result = compare(scores([0.0] * 20), scores([1.0] * 20))
    assert result["verdict"] == PASS and result["models"][0]["improved"]


def test_more_failed_calls_fail_even_when_scores_hold() -> None:
    # Scores are already 0, so failing calls cost no score, but they still count.
    base = scores([0.0] * 20)
    new = [row(n, score=0.0, status="failed" if n < 4 else "answered") for n in range(20)]
    model = compare(base, new)["models"][0]
    assert model["verdict"] == FAIL
    assert "failed calls rose from 0% to 20%" in model["reasons"][0]


def test_cost_is_checked_only_when_a_limit_is_set() -> None:
    base, dearer = scores(EIGHTY, cost=0.001), scores(EIGHTY, cost=0.0015)
    assert compare(base, dearer)["verdict"] == PASS
    model = compare(base, dearer, Limits(max_cost_rise=0.2))["models"][0]
    assert model["verdict"] == FAIL and model["cost_rise"] == pytest.approx(0.5)


def test_items_the_cap_left_out_are_not_compared() -> None:
    new = [row(n, status="not_run") if n >= 5 else row(n) for n in range(20)]
    result = compare(scores(EIGHTY), new)
    assert result["verdict"] == UNSURE
    assert result["models"][0]["items"] == 5


def test_a_missing_model_fails_and_others_still_count() -> None:
    base = scores(EIGHTY, "a") + scores(EIGHTY, "b")
    result = compare(base, scores(EIGHTY, "a"))
    verdicts = {m["model"]: m["verdict"] for m in result["models"]}
    assert verdicts == {"a": PASS, "b": FAIL} and result["verdict"] == FAIL
    assert compare(base, scores(EIGHTY, "a"), models=["a"])["verdict"] == PASS


def test_different_suites_or_graders_are_refused() -> None:
    with pytest.raises(GateError, match="suite"):
        compare(scores(EIGHTY), scores(EIGHTY, suite="other"))
    with pytest.raises(GateError, match="grader"):
        compare(scores(EIGHTY), scores(EIGHTY, grader="judge"))
    with pytest.raises(GateError):
        compare([], scores(EIGHTY))


def _write_run(root: Path, run_id: str, rows: list[dict[str, Any]]) -> None:
    for r in rows:
        r["run_id"] = run_id
    write_results(rows, root / run_id / "results.parquet")


def test_the_cli_keeps_a_baseline_and_gates_runs_against_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SWITCHYARD_EVALS_RESULTS", str(tmp_path))
    _write_run(tmp_path, "smoke-1", scores(EIGHTY))
    _write_run(tmp_path, "smoke-2", scores(EIGHTY))
    _write_run(tmp_path, "smoke-3", scores([0.0] * 20))

    assert main(["gate", "smoke-2"]) == 2  # nothing kept yet
    assert "No baseline found" in capsys.readouterr().err

    assert main(["baseline", "smoke-1"]) == 0
    kept = json.loads((tmp_path / "baselines" / "smoke.exact.json").read_text())
    assert kept["run_id"] == "smoke-1" and kept["models"] == ["m"]

    assert main(["gate", "smoke-2"]) == 0
    assert "The gate passed" in capsys.readouterr().out
    assert main(["gate", "smoke-3"]) == 1
    assert json.loads((tmp_path / "smoke-3" / "gate.json").read_text())["verdict"] == FAIL

    # A run named outright, and a run measured against a worse one, which it beats.
    assert main(["gate", "smoke-2", "--baseline", "smoke-3"]) == 0
    assert main(["gate", "smoke-2", "--baseline", str(tmp_path / "nowhere.parquet")]) == 2
    assert main(["gate", "smoke-2", "--min-items", "50"]) == 3
    assert main(["baseline", "no-such-run"]) == 1
