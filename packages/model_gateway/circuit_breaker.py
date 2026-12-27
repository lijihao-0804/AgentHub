"""Process-local route availability and workspace credential throttling."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID
from weakref import WeakValueDictionary

from packages.model_gateway.egress import ProviderEgressError, effective_provider_base_url
from packages.model_gateway.errors import ModelGatewayErrorCode


class _ClosedGeneration:
    """Shared only by overlapping attempts before the next circuit opening."""


@dataclass
class _CircuitState:
    consecutive_failures: int = 0
    opened_at: float | None = None
    probe: object | None = None
    anonymous_until: float | None = None


@dataclass(frozen=True)
class _Key:
    provider: str
    model: str
    endpoint: bytes
    workspace_id: str | None = None
    credential_id: UUID | None = None


def _route(provider: str, model: str, base_url: str | None = None) -> _Key:
    provider = provider.strip().lower().replace("_", "-")
    try:
        endpoint = effective_provider_base_url(provider, base_url)
    except ProviderEgressError:
        # Custom adapters may have no builtin default. Leave validation to
        # the transport and keep even malformed URLs out of diagnostic keys.
        endpoint = base_url or ""
    return _Key(provider, model.strip(), hashlib.sha256(endpoint.encode()).digest())


_UNTRACKED = object()


@dataclass(frozen=True)
class CircuitAttempt:
    breaker: ModelCircuitBreaker
    route: _Key
    route_ticket: object
    quota: _Key
    quota_ticket: object

    def success(self) -> None:
        self.breaker._settle(self.route, self.route_ticket, True)
        self.breaker._settle(self.quota, self.quota_ticket, True)

    def release(self) -> None:
        self.breaker._settle(self.route, self.route_ticket, None)
        self.breaker._settle(self.quota, self.quota_ticket, None)

    def failure(self, code: ModelGatewayErrorCode) -> None:
        # Only explicit route failures may suppress other tenants' sends.
        # Timeouts also reflect local profile deadlines and stream consumer delay.
        route_failure = code is ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
        self.breaker._settle(self.route, self.route_ticket, False if route_failure else None)
        self.breaker._settle(self.quota, self.quota_ticket, None if route_failure else False)


class ModelCircuitBreaker:
    """Each open scope admits one probe. Healthy scopes retain no idle state."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
        max_states: int = 4096,
    ) -> None:
        if failure_threshold < 1 or max_states < 1:
            raise ValueError("failure_threshold and max_states must be at least 1")
        if recovery_timeout_seconds < 0:
            raise ValueError("recovery_timeout_seconds must be non-negative")
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self._clock = clock or time.monotonic
        self._max_states = max_states
        self._states: OrderedDict[_Key, _CircuitState] = OrderedDict()
        self._closed: WeakValueDictionary[_Key, _ClosedGeneration] = WeakValueDictionary()
        self._lock = threading.Lock()

    def acquire_attempt(
        self,
        provider: str,
        model: str,
        *,
        base_url: str | None,
        workspace_id: str,
        credential_id: UUID,
    ) -> CircuitAttempt | None:
        route = _route(provider, model, base_url)
        quota = _Key(route.provider, route.model, route.endpoint, workspace_id, credential_id)
        now = self._clock()
        with self._lock:
            # Check both before claiming either probe so a blocked credential
            # cannot strand the shared route in half-open state.
            if not self._available(quota, now) or not self._available(route, now):
                return None
            return CircuitAttempt(self, route, self._claim(route), quota, self._claim(quota))

    def _available(self, key: _Key, now: float) -> bool:
        state = self._states.get(key)
        if state and state.anonymous_until is not None and now >= state.anonymous_until:
            state.probe = state.anonymous_until = None
        return (
            state is None
            or state.opened_at is None
            or (state.probe is None and now - state.opened_at >= self.recovery_timeout_seconds)
        )

    def _claim(self, key: _Key) -> object:
        state = self._states.get(key)
        if state is None or state.opened_at is None:
            return self._closed.setdefault(key, _ClosedGeneration())
        state.probe = object()
        return state.probe

    def allow(self, provider: str, model: str) -> bool:
        """Legacy boolean admission cannot return a ticket. Bound its probe lifetime."""
        key = _route(provider, model)
        now = self._clock()
        with self._lock:
            if not self._available(key, now):
                return False
            state = self._states.get(key)
            if state and state.opened_at is not None:
                self._claim(key)
                # Even when reopening is immediate, do not admit another
                # boolean caller in the same burst.
                state.anonymous_until = now + (self.recovery_timeout_seconds or 1.0)
            return True

    def acquire(self, provider: str, model: str) -> tuple[str, str, object] | None:
        """Single-scope API for the provider's default endpoint."""
        key = _route(provider, model)
        now = self._clock()
        with self._lock:
            if not self._available(key, now):
                return None
            return provider, model, self._claim(key)

    def record_success(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        self._settle(_route(provider, model), ticket, True)

    def release_probe(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        self._settle(_route(provider, model), ticket, None)

    def record_failure(self, provider: str, model: str, ticket: object = _UNTRACKED) -> None:
        self._settle(_route(provider, model), ticket, False)

    def _settle(self, key: _Key, ticket: object, success: bool | None) -> None:
        with self._lock:
            state = self._states.get(key)
            owner = state.probe if state and state.opened_at is not None else self._closed.get(key)
            if ticket is not _UNTRACKED and (ticket is None or ticket is not owner):
                return
            if (
                ticket is _UNTRACKED
                and state is not None
                and state.probe is not None
                and state.anonymous_until is None
            ):
                return  # A late legacy result cannot settle a ticketed probe.
            if state is not None:
                state.anonymous_until = None
            if success is None:
                if state:
                    state.probe = None
                return
            if success:
                self._states.pop(key, None)
                return
            if state is None:
                if len(self._states) >= self._max_states:
                    # Evict the oldest failure, never an in-flight probe.
                    now = self._clock()
                    victim = next(
                        (
                            k
                            for k, v in self._states.items()
                            if v.probe is None
                            or (v.anonymous_until is not None and now >= v.anonymous_until)
                        ),
                        None,
                    )
                    if victim is None:
                        return
                    self._states.pop(victim)
                    self._closed.pop(victim, None)
                state = self._states[key] = _CircuitState()
            self._states.move_to_end(key)
            state.consecutive_failures += 1
            state.probe = None
            if state.opened_at is not None or state.consecutive_failures >= self.failure_threshold:
                self._closed.pop(key, None)
                state.opened_at = self._clock()


__all__ = ["CircuitAttempt", "ModelCircuitBreaker"]
