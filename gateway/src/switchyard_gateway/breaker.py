"""A circuit breaker per provider.

After ``failure_threshold`` consecutive failures a provider's circuit opens and requests
skip it for ``cooldown_seconds``. Then one trial request is let through: success closes
the circuit, failure opens it again for another cooldown.

Results from calls that started before the circuit opened are ignored. Without that, a
hanging provider keeps its circuit open long after it recovers: every request that was
already waiting when the circuit opened times out later and would restart the cooldown.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _State:
    failures: int = 0
    opened_at: float | None = None
    trial_in_flight: bool = False


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.threshold = failure_threshold
        self.cooldown = cooldown_seconds
        self._clock = clock
        self._states: dict[str, _State] = {}

    def now(self) -> float:
        """The breaker's clock. Pass a reading taken when a call starts to the result methods."""
        return self._clock()

    def _state(self, provider: str) -> _State:
        return self._states.setdefault(provider, _State())

    @staticmethod
    def _stale(state: _State, started_at: float | None) -> bool:
        return (
            state.opened_at is not None and started_at is not None and started_at < state.opened_at
        )

    def allow(self, provider: str) -> bool:
        state = self._state(provider)
        if state.opened_at is None:
            return True
        if self._clock() - state.opened_at < self.cooldown:
            return False
        if state.trial_in_flight:
            return False
        state.trial_in_flight = True
        return True

    def success(self, provider: str, started_at: float | None = None) -> None:
        state = self._states.get(provider)
        if state is not None and self._stale(state, started_at):
            return
        self._states[provider] = _State()

    def failure(self, provider: str, started_at: float | None = None) -> None:
        state = self._state(provider)
        if self._stale(state, started_at):
            return
        state.trial_in_flight = False
        state.failures += 1
        if state.opened_at is not None or state.failures >= self.threshold:
            state.opened_at = self._clock()

    def release(self, provider: str, started_at: float | None = None) -> None:
        """End a trial that proved nothing either way, such as a cancelled request or a
        malformed one, so the next request can try the provider again."""
        state = self._states.get(provider)
        if state is not None and not self._stale(state, started_at):
            state.trial_in_flight = False

    def is_open(self, provider: str) -> bool:
        state = self._states.get(provider)
        if state is None or state.opened_at is None:
            return False
        return self._clock() - state.opened_at < self.cooldown
