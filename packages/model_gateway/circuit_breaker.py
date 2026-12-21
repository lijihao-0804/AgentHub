"""Small in-process circuit breakers for provider/model attempts."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _CircuitState:
    consecutive_failures: int = 0
    opened_at: float | None = None
    half_open_probe_in_flight: bool = False


class ModelCircuitBreaker:
    """A per-provider/model circuit breaker with a single half-open probe."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if recovery_timeout_seconds < 0:
            raise ValueError("recovery_timeout_seconds must be non-negative")
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self._clock = clock or time.monotonic
        self._states: dict[tuple[str, str], _CircuitState] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(provider: str, model: str) -> tuple[str, str]:
        return provider.strip().lower(), model.strip()

    def allow(self, provider: str, model: str) -> bool:
        """Return whether an adapter call may start for this provider/model."""

        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            state = self._states.get(key)
            if state is None or state.opened_at is None:
                return True
            if now - state.opened_at < self.recovery_timeout_seconds:
                return False
            if state.half_open_probe_in_flight:
                return False
            state.half_open_probe_in_flight = True
            return True

    def record_success(self, provider: str, model: str) -> None:
        key = self._key(provider, model)
        with self._lock:
            self._states.pop(key, None)

    def release_probe(self, provider: str, model: str) -> None:
        key = self._key(provider, model)
        with self._lock:
            state = self._states.get(key)
            if state is not None:
                state.half_open_probe_in_flight = False

    def record_failure(self, provider: str, model: str) -> None:
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            state = self._states.setdefault(key, _CircuitState())
            state.consecutive_failures += 1
            state.half_open_probe_in_flight = False
            if state.opened_at is not None or state.consecutive_failures >= self.failure_threshold:
                state.opened_at = now


__all__ = ["ModelCircuitBreaker"]
