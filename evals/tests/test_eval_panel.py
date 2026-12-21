"""Two judges, and a person only where they disagree."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from switchyard_evals.grading import serve
from switchyard_evals.panel import disputed, is_disputed, panel, pick_runs, report, settle


def _run(root: Path, run_id: str, suite: str, judge: str, scores: dict[str, int]) -> None:
    folder = root / run_id
    folder.mkdir(parents=True)
    summary = {"run_id": run_id, "suite": suite, "grader": "judge", "judge_model": judge}
    (folder / "summary.json").write_text(json.dumps(summary))
    rows = [{"item_id": i, "model": "recorded", "judge_score": s} for i, s in scores.items()]
    pq.write_table(pa.Table.from_pylist(rows), folder / "results.parquet")


def test_a_dispute_is_two_points_apart_or_across_the_pass_line() -> None:
    assert not is_disputed(4, 5) and not is_disputed(1, 2)
    assert is_disputed(3, 4)  # one point, but one fails it and the other passes it
    assert is_disputed(1, 3) and is_disputed(5, 2)


def test_disputes_come_furthest_apart_first() -> None:
    first = {"a": 5, "b": 3, "c": 1, "d": 4, "only-first": 1}
    second = {"a": 4, "b": 4, "c": 5, "d": 4, "only-second": 5}
    assert disputed(first, second) == ["c", "b"]


def test_answers_are_settled_by_the_judges_by_you_or_wait() -> None:
    first = {"agree": 5, "graded": 2, "waits": 1}
    second = {"agree": 4, "graded": 5, "waits": 4}
    result = settle(first, second, human={"graded": 4, "agree": 1})
    assert result["by_judges"] == 1 and result["by_you"] == 1 and result["waiting"] == ["waits"]
    assert result["sided"] == {"first": 0, "second": 1, "neither": 0}
    # agree settles at 4.5 (0.875), graded at your 4 (0.75); your grade of an agreed one is unused
    assert result["score"] == pytest.approx((0.875 + 0.75) / 2)
    assert result["pass"] == 1.0
    assert "1 disputed answers wait" in report([("A", "r1"), ("B", "r2")], result)


@pytest.mark.parametrize(
    ("rule", "settled", "passed"),
    [("higher", {"split": 4, "far": 5}, 1.0), ("mean", {"split": 3.5, "far": 3.0}, 0.0)],
)
def test_a_rule_can_settle_the_disputes_nobody_graded(
    rule: str, settled: dict[str, float], passed: float
) -> None:
    first = {"agree": 5, "split": 3, "far": 1, "graded": 2}
    second = {"agree": 5, "split": 4, "far": 5, "graded": 5}
    result = settle(first, second, human={"graded": 2}, disputes=rule)
    assert result["waiting"] == [] and result["by_rule"] == 2 and result["rule"] == rule
    assert {i: result["settled"][i] for i in ("split", "far")} == settled
    assert result["settled"]["graded"] == 2, "a hand grade wins over the rule"
    assert result["settled"]["agree"] == 5
    assert result["pass"] == pytest.approx((1 + 2 * passed) / 4)
    with pytest.raises(ValueError, match="one of you, higher, mean"):
        settle(first, second, human={}, disputes="coin")


def test_the_newest_run_of_each_of_two_judges_is_compared(tmp_path: Path) -> None:
    _run(tmp_path, "s-20261219-1000-aaaa", "s", "sonnet", {"x": 1})
    _run(tmp_path, "s-20261219-1100-bbbb", "s", "sonnet", {"x": 4})
    _run(tmp_path, "s-20261219-1200-cccc", "s", "opus", {"x": 5})
    _run(tmp_path, "other-20261219-1300-dddd", "other", "haiku", {"x": 1})
    runs = pick_runs(tmp_path, "s")
    assert runs == [("opus", "s-20261219-1200-cccc"), ("sonnet", "s-20261219-1100-bbbb")]
    _, result = panel(tmp_path, "s", human={})
    assert result["by_judges"] == 1


def test_one_judge_or_the_same_judge_twice_is_refused(tmp_path: Path) -> None:
    _run(tmp_path, "s-1-a", "s", "sonnet", {"x": 1})
    with pytest.raises(ValueError, match="found 1"):
        pick_runs(tmp_path, "s")
    _run(tmp_path, "s-2-b", "s", "sonnet", {"x": 2})
    with pytest.raises(ValueError, match="different judges"):
        pick_runs(tmp_path, "s", "s-1-a,s-2-b")


def test_the_grading_page_can_show_only_the_disputed_answers(tmp_path: Path) -> None:
    suite = tmp_path / "s.jsonl"
    suite.write_text(
        "".join(
            json.dumps({"id": i, "prompt": "Say hi", "answer": "hi", "task": "t"}) + "\n"
            for i in ("x1", "x2", "x3")
        )
    )
    grades = tmp_path / "grades.jsonl"
    grades.write_text('{"id": "x1", "score": 4}\n')  # an earlier grade of an item not shown
    server = serve(str(suite), str(grades), port=0, only=["x3", "x2"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/items"
        with urllib.request.urlopen(url, timeout=5) as response:
            items = json.loads(response.read())
        assert [i["id"] for i in items["items"]] == ["x3", "x2"]
        assert items["grades"] == {} and items["target"] == 2
    finally:
        server.shutdown()
        server.server_close()
