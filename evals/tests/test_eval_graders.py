"""The graders and the judge's reply parser."""

from __future__ import annotations

import pytest
from switchyard_evals import graders


def test_exact_ignores_case_punctuation_and_articles() -> None:
    assert graders.exact("The Canberra.", "canberra") == 1.0
    assert graders.exact("Sydney", "Canberra") == 0.0


def test_token_f1_gives_partial_credit() -> None:
    assert graders.token_f1("the red fox", "red fox") == 1.0
    assert graders.token_f1("a red dog", "red fox") == pytest.approx(0.5)
    assert graders.token_f1("", "") == 1.0
    assert graders.token_f1("anything", "") == 0.0


def test_label_reads_the_first_word_or_line() -> None:
    assert graders.label("positive\nBecause the reviewer liked it.", "Positive") == 1.0
    assert graders.label("Negative, mostly", "negative") == 1.0
    assert graders.label("neutral", "negative") == 0.0
    assert graders.label("", "negative") == 0.0


def test_judge_replies_are_read_leniently() -> None:
    assert graders.parse_judgment('{"score": 4, "reason": "fine"}').score == 4
    wrapped = graders.parse_judgment('Here you go:\n```json\n{"score": 2, "reason": "x"}\n```')
    assert wrapped.score == 2 and not wrapped.passed
    assert graders.parse_judgment("Score: 5").passed
    with pytest.raises(ValueError):
        graders.parse_judgment("no idea")


def test_a_judgment_maps_to_zero_to_one() -> None:
    assert graders.Judgment(1, "").value == 0.0
    assert graders.Judgment(5, "").value == 1.0
    assert graders.Judgment(4, "").passed


def test_the_judge_sees_the_reference_only_when_there_is_one() -> None:
    request = [{"role": "user", "content": "Capital of Australia?"}]
    with_ref = graders.judge_messages(request, "Canberra", "Canberra")[1]["content"]
    without = graders.judge_messages(request, "", "Canberra")[1]["content"]
    assert "reference answer" in with_ref and "reference answer" not in without


def test_last_line_reads_past_shown_working() -> None:
    working = 'Spelling "necessary" backwards: y-r-a-s-s-e-c-e-n\n\nyrassecen'
    assert graders.exact(working, "yrassecen") == 0.0
    assert graders.last_line(working, "yrassecen") == 1.0
    assert graders.last_line("", "x") == 0.0
