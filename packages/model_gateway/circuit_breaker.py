"""Small in-process circuit breakers for provider/model attempts."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from weakref import WeakValueDictionary


class _ClosedGeneration:
    """Shared only by overlapping attempts before the next circuit opening."""


@dataclass
class _CircuitState:
    consecutive_failures: int = 0
    opened_at: float | None = None
    probe: object | None = None


_UNTRACKED = object()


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
        self._closed: WeakValueDictionary[tuple[str, str], _ClosedGeneration] = (
            WeakValueDictionary()
        )
        self._lock = threading.Lock()

    @staticmethod
    def _key(provider: str, model: str) -> tuple[str, str]:
        return provider.strip().lower(), model.strip()

    def allow(self, provider: str, model: str) -> bool:
        """Return whether an adapter call may start for this provider/model."""

        return self.acquire(provider, model) is not None

    def acquire(self, provider: str, model: str) -> tuple[str, str, object | None] | None:
        """Only the attempt holding the current probe may settle an open circuit."""
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            state = self._states.get(key)
            if state is None or state.opened_at is None:
                generation = self._closed.setdefault(key, _ClosedGeneration())
                return provider, model, generation
            if now - state.opened_at < self.recovery_timeout_seconds or state.probe is not None:
                return None
            state.probe = object()
            return provider, model, state.probe

    def _owns(self, key: tuple[str, str], state: _CircuitState, ticket: object) -> bool:
        if ticket is _UNTRACKED:
            return True
        if state.opened_at is None:
            return ticket is not None and ticket is self._closed.get(key)
        return ticket is not None and ticket is state.probe

    def record_success(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        key = self._key(provider, model)
        with self._lock:
            state = self._states.get(key)
            if state is not None and self._owns(key, state, ticket):
                self._states.pop(key)

    def release_probe(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        key = self._key(provider, model)
        with self._lock:
            state = self._states.get(key)
            if state is not None and self._owns(key, state, ticket):
                state.probe = None

    def record_failure(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            state = self._states.get(key) or _CircuitState()
            if not self._owns(key, state, ticket):
                return
            self._states[key] = state
            state.consecutive_failures += 1
            state.probe = None
            if state.opened_at is not None or state.consecutive_failures >= self.failure_threshold:
                self._closed.pop(key, None)
                state.opened_at = now


__all__ = ["ModelCircuitBreaker"]
