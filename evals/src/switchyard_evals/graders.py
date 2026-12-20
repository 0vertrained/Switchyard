"""Graders: how an answer is scored against its item, from 0 to 1.

    exact      1 when the answer, normalized, is the reference, normalized
    last_line  the same, on the answer's last line alone, for models that show their working
               before the answer even when told not to
    token_f1   the overlap of the answer's words with the reference's (SQuAD's F1)
    label      1 when the answer's first word or line is the reference label
    judge      a model reads the item, the reference if there is one, and the answer, and scores
               it from 1 to 5; that is mapped to 0 to 1, and 4 or more counts as a pass
    none       no grade: the run only answers, to be judged later as a suite of its own (see
               replay.py), so that every judge grades the very same answers

Normalizing lowercases, drops punctuation and English articles, and squeezes spaces, so
"The Canberra." and "canberra" are the same answer.
"""

from __future__ import annotations

import json
import re
import string
from collections import Counter
from dataclasses import dataclass

GRADERS = ("exact", "last_line", "token_f1", "label", "judge", "none")
PASS_SCORE = 4

_ARTICLES = re.compile(r"\b(a|an|the)\b")
_PUNCTUATION = str.maketrans("", "", string.punctuation)


def normalize(text: str) -> str:
    text = text.lower().translate(_PUNCTUATION)
    return " ".join(_ARTICLES.sub(" ", text).split())


def exact(answer: str, reference: str) -> float:
    return 1.0 if normalize(answer) == normalize(reference) else 0.0


def last_line(answer: str, reference: str) -> float:
    lines = [line for line in answer.strip().splitlines() if line.strip()]
    return exact(lines[-1], reference) if lines else 0.0


def token_f1(answer: str, reference: str) -> float:
    got, want = normalize(answer).split(), normalize(reference).split()
    if not got or not want:
        return 1.0 if got == want else 0.0
    common = sum((Counter(got) & Counter(want)).values())
    if common == 0:
        return 0.0
    precision, recall = common / len(got), common / len(want)
    return 2 * precision * recall / (precision + recall)


def label(answer: str, reference: str) -> float:
    lines = [line for line in answer.strip().splitlines() if line.strip()]
    first = normalize(lines[0]) if lines else ""
    want = normalize(reference)
    return 1.0 if first == want or (first.split()[:1] == [want]) else 0.0


SCORERS = {"exact": exact, "last_line": last_line, "token_f1": token_f1, "label": label}


@dataclass(frozen=True)
class Judgment:
    score: int  # 1 to 5
    reason: str

    @property
    def value(self) -> float:
        return (self.score - 1) / 4

    @property
    def passed(self) -> bool:
        return self.score >= PASS_SCORE


JUDGE_SYSTEM = """You grade answers for an evaluation. You are shown the request a model was \
given, a reference answer when there is one, and the model's answer. Judge only the answer.

Score it from 1 to 5:
5  fully correct and complete; does everything the request asks, in the form it asks for
4  correct, with small lapses that would not mislead anyone or break anything
3  partly correct; a reader would have to fix something real
2  mostly wrong, or misses the form the request requires
1  wrong, empty, or refuses without reason

When there is a reference, an answer that says the same thing in other words is correct.
Reply with JSON only: {"score": <1-5>, "reason": "<one sentence>"}"""


def judge_messages(
    request: list[dict[str, str]], reference: str, answer: str
) -> list[dict[str, str]]:
    shown = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in request)
    parts = [f"## The request\n{shown}"]
    if reference:
        parts.append(f"## The reference answer\n{reference}")
    parts.append(f"## The answer to grade\n{answer or '(empty)'}")
    return [
        {"role": "system", "content": JUDGE_SYSTEM},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


_JSON = re.compile(r"\{.*\}", re.DOTALL)


def parse_judgment(text: str) -> Judgment:
    """The judge's reply, read leniently: the first JSON object in it, or a bare score."""
    match = _JSON.search(text)
    if match:
        try:
            data = json.loads(match.group(0))
            score = int(data["score"])
            if 1 <= score <= 5:
                return Judgment(score, str(data.get("reason", ""))[:500])
        except (ValueError, KeyError, TypeError):
            pass
    bare = re.search(r"\b([1-5])\b", text)
    if bare:
        return Judgment(int(bare.group(1)), "read from a reply that was not JSON")
    raise ValueError(f"the judge's reply has no score: {text[:200]!r}")
