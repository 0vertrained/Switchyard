"""Adapters that speak each provider's API and hand back OpenAI-format results."""

from __future__ import annotations

import httpx

from ..config import ProviderConfig
from .anthropic import AnthropicProvider
from .base import BatchProvider, BatchResult, BatchStatus, Provider, ProviderError, UpstreamStream
from .openai_compat import OpenAICompatProvider

__all__ = [
    "BatchProvider",
    "BatchResult",
    "BatchStatus",
    "Provider",
    "ProviderError",
    "UpstreamStream",
    "build_provider",
]


def build_provider(
    name: str, config: ProviderConfig, transport: httpx.AsyncBaseTransport | None = None
) -> Provider:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    client = httpx.AsyncClient(
        base_url=config.base_url.rstrip("/"),
        limits=limits,
        transport=transport,
        timeout=httpx.Timeout(config.timeouts.total, connect=config.timeouts.connect),
    )
    if config.kind == "anthropic":
        return AnthropicProvider(name, config, client)
    return OpenAICompatProvider(name, config, client)
