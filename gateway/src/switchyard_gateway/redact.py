"""Masks common personal identifiers in message text before a request leaves.

This is a light first line for keys that turn redaction on: email addresses, phone
numbers, US Social Security numbers and card-like digit runs. It is not a full PII
detector; content stored for shadow mode or judging later goes through a proper one.
"""

from __future__ import annotations

import re
from typing import Any

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("[EMAIL]", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("[SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[CARD]", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    (
        "[PHONE]",
        re.compile(r"(?<!\w)(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}\b"),
    ),
]


def redact_text(text: str) -> tuple[str, int]:
    count = 0
    for label, pattern in _PATTERNS:
        text, hits = pattern.subn(label, text)
        count += hits
    return text, count


def redact_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Return a copy of the messages with identifiers masked, and how many were masked."""
    total = 0
    cleaned: list[dict[str, Any]] = []
    for message in messages:
        copy = dict(message)
        content = copy.get("content")
        if isinstance(content, str):
            copy["content"], hits = redact_text(content)
            total += hits
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text, hits = redact_text(str(part.get("text", "")))
                    total += hits
                    parts.append({**part, "text": text})
                else:
                    parts.append(part)
            copy["content"] = parts
        cleaned.append(copy)
    return cleaned, total
