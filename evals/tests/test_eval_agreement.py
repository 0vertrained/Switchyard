"""The judge-agreement numbers, and the grading page's API."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from switchyard_evals.agreement import agreement, cohen_kappa, read_grades
from switchyard_evals.grading import serve


def test_kappa_is_one_for_full_agreement_and_zero_for_chance() -> None:
    assert cohen_kappa([(True, True), (False, False)]) == 1.0
    # Both say pass half the time, independently: agreement is what chance gives.
    chance = [(True, True), (True, False), (False, True), (False, False)]
    assert cohen_kappa(chance) == pytest.approx(0.0)
    assert cohen_kappa([]) is None


def test_agreement_reports_exact_near_pass_fail_and_bias() -> None:
    human = {"a": 5, "b": 4, "c": 2, "d": 1, "only-human": 3}
    judge = {"a": 5, "b": 5, "c": 4, "d": 1, "only-judge": 2}
    result = agreement(human, judge)
    assert result["items"] == 4
    assert result["exact"] == 0.5 and result["within_one"] == 0.75
    assert result["pass_fail"] == 0.75  # c: the person fails it, the judge passes it
    assert result["bias"] == pytest.approx(0.75)
    assert result["furthest_apart"][0] == {"id": "c", "human": 2, "judge": 4}


def test_the_latest_grade_for_an_item_wins(tmp_path: Path) -> None:
    path = tmp_path / "grades.jsonl"
    path.write_text('{"id": "a", "score": 2}\n{"id": "a", "score": 5}\n')
    assert read_grades(path)["a"]["score"] == 5
    assert read_grades(tmp_path / "none.jsonl") == {}


def _call(url: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_the_grading_page_saves_each_grade_as_it_is_given(tmp_path: Path) -> None:
    suite = tmp_path / "s.jsonl"
    suite.write_text(
        json.dumps({"id": "x1", "prompt": "Say hi", "answer": "hi", "task": "t"}) + "\n"
    )
    grades = tmp_path / "grades" / "s.jsonl"
    server = serve(str(suite), str(grades), port=0)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(base + "/", timeout=5) as page:  # noqa: S310
            assert b"Grade answers" in page.read()
        status, items = _call(base + "/api/items")
        assert status == 200 and items["items"][0]["answer"] == "hi" and items["grades"] == {}
        assert _call(base + "/api/grade", {"id": "x1", "score": 9})[0] == 400
        assert _call(base + "/api/grade", {"id": "nope", "score": 3})[0] == 400
        status, saved = _call(base + "/api/grade", {"id": "x1", "score": 4, "note": "fine"})
        assert status == 200 and saved["graded"] == 1
        assert read_grades(grades)["x1"]["note"] == "fine"
    finally:
        server.shutdown()
        server.server_close()
