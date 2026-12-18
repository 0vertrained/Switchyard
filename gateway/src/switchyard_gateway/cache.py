"""An exact-match response cache, scoped to the calling key.

Only non-streaming requests at temperature 0 are cached, because any other request asks
for a fresh sample. Entries are keyed by the caller's key id plus a hash of the request,
so one key can never read another key's cached answer. Keys marked sensitive are never
cached at all.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .records import Usage


@dataclass(slots=True)
class CachedResponse:
    body: dict[str, Any]
    provider: str
    model: str
    usage: Usage
    stored_at: float


def request_fingerprint(body: dict[str, Any]) -> str:
    """A stable hash of a request, ignoring fields that do not change the answer."""
    material = {k: v for k, v in body.items() if k not in {"stream", "stream_options", "user"}}
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def is_cacheable(body: dict[str, Any]) -> bool:
    return not body.get("stream") and body.get("temperature") == 0 and body.get("n", 1) == 1


class ResponseCache:
    def __init__(
        self,
        max_entries: int,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_entries = max_entries
        self.ttl = ttl_seconds
        self._clock = clock
        self._entries: OrderedDict[str, CachedResponse] = OrderedDict()

    @staticmethod
    def _slot(key_id: str, fingerprint: str) -> str:
        return f"{key_id}:{fingerprint}"

    def get(self, key_id: str, fingerprint: str) -> CachedResponse | None:
        slot = self._slot(key_id, fingerprint)
        entry = self._entries.get(slot)
        if entry is None:
            return None
        if self._clock() - entry.stored_at > self.ttl:
            del self._entries[slot]
            return None
        self._entries.move_to_end(slot)
        return entry

    def put(
        self,
        key_id: str,
        fingerprint: str,
        body: dict[str, Any],
        provider: str,
        model: str,
        usage: Usage,
    ) -> None:
        slot = self._slot(key_id, fingerprint)
        self._entries[slot] = CachedResponse(body, provider, model, usage, self._clock())
        self._entries.move_to_end(slot)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)
