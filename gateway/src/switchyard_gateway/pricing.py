"""Turns token counts into dollars using the prices in the routing config."""

from __future__ import annotations

from .config import Price
from .records import Usage


class PriceBook:
    def __init__(self, prices: dict[str, Price]):
        self._prices = prices

    def known(self, provider: str, model: str) -> bool:
        return f"{provider}/{model}" in self._prices

    def cost(self, provider: str, model: str, usage: Usage) -> float:
        """Dollars for this usage, or 0.0 when no price is configured for the model."""
        price = self._prices.get(f"{provider}/{model}")
        if price is None:
            return 0.0
        dollars = (
            usage.input_tokens * price.input_per_mtok + usage.output_tokens * price.output_per_mtok
        ) / 1_000_000
        return round(dollars, 8)
