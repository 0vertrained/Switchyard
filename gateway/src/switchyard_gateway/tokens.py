"""Sizing text in tokens before a provider has counted them: for usage a provider does not
report, and for the prompt size a routing policy sees. Both the gateway and the eval engine use
these, so a policy scored offline sees the same sizes it would see live."""

from __future__ import annotations

from typing import Any


def estimate_tokens(chars: int) -> int:
    """About four characters per token for English text. Used only when a provider
    does not report usage, and every such record is marked as estimated."""
    return max(1, round(chars / 4)) if chars else 0


def content_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total
