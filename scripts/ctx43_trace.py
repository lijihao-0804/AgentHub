"""Content-free evidence for a single context-management trial, including failed attempts."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from scripts.ctx43_lineage import diagnose, scoped_ref

STAGES = ("authorized", "retrieved", "selected", "compressed", "delivered")
POLICIES = ("full", "runtime", "tail", "mask", "summary", "state", "hybrid")
ACTIONS = ("write", "answer", "deny", "unknown", "check")


@dataclass(frozen=True)
class Scope:
    workspace: str
    actor: str
    thread: str
    run: str
    snapshot: str
    secret: bytes = field(repr=False)

    def __post_init__(self):
        self.ref("scope")

    def ref(self, source):
        return scoped_ref(
            self.secret,
            workspace=self.workspace,
            actor=self.actor,
            thread=self.thread,
            run=self.run,
            snapshot=self.snapshot,
            source=source,
        )


@dataclass(frozen=True)
class Attempt:
    scope: Scope
    request: str
    ids: tuple[str, ...]
    success: bool


@dataclass(frozen=True)
class Compression:
    strategy: str
    window: int
    reserve: int
    threshold: int
    before: int
    estimated: int
    # Event ranges are half-open in the authorized input.
    replaced: tuple[tuple[int, int], ...]
    revision: int
    cached: bool | None
    fallback: str | None
    durations: dict[str, float]
    regions: dict[str, int]

    def record(self, length: int):
        integers = (
            self.window,
            self.reserve,
            self.threshold,
            self.before,
            self.estimated,
            self.revision,
            *self.regions.values(),
        )
        if any(type(v) is not int or v < 0 for v in integers):
            raise ValueError("invalid budget")
        if (
            not 0 < self.reserve < self.window
            or not self.estimated <= self.window - self.reserve
            or not 0 < self.threshold <= self.window - self.reserve
        ):
            raise ValueError("budget overflow")
        if self.strategy not in (
            *POLICIES,
            "selective",
            "witness",
            "linked",
            "resolved",
            "adaptive",
            "matched",
            "composed",
            "explicit",
            "expanded",
            "pathwise",
            "factbound",
            "frontier",
            "prompt",
        ) or self.fallback not in (
            None,
            "timeout",
            "invalid",
            "stale",
            "budget",
            "lease",
            "unavailable",
        ):
            raise ValueError("unknown strategy or fallback")
        if self.cached is not None and type(self.cached) is not bool:
            raise ValueError("unknown cache state")
        if not self.regions or self.regions.keys() - {
            "policy",
            "history",
            "tools",
            "memory",
            "evidence",
            "state",
            "task",
            "overhead",
        }:
            raise ValueError("invalid allocation")
        if (
            not self.durations
            or self.durations.keys()
            - {"retrieval", "compression", "admission", "model", "tool", "total"}
            or any(
                type(v) not in (int, float) or not math.isfinite(v) or v < 0
                for v in self.durations.values()
            )
        ):
            raise ValueError("invalid timings")
        last = 0
        for start, end in self.replaced:
            if type(start) is not int or type(end) is not int or not last <= start < end <= length:
                raise ValueError("invalid range")
            last = end
        return dict(
            strategy=self.strategy,
            version="ctx43-v1",
            window=self.window,
            reserve=self.reserve,
            threshold=self.threshold,
            before=self.before,
            estimated=self.estimated,
            replaced=self.replaced,
            revision=self.revision,
            cached=self.cached,
            fallback=self.fallback,
            durations=dict(self.durations),
            regions=dict(self.regions),
        )


def _ordered_subset(ids: list[str] | tuple[str, ...], previous: list[str]) -> bool:
    """Each match consumes the prefix through that ID in the previous timeline."""
    remaining = iter(previous)
    return all(event_id in remaining for event_id in ids)


def trace(
    scope: Scope,
    *,
    stages: dict[str, list[str]],
    attempts: list[Attempt],
    required: list[list[str]],
    correct: bool,
    action: str,
    effect: str,
    compression: Compression,
):
    """Recompute the last successful projection. A missing receipt never becomes a hit."""
    if set(stages) != set(STAGES[:-1]) or type(correct) is not bool:
        raise ValueError("incomplete observation")
    if action not in (*ACTIONS, "invalid") or effect not in (
        "unchanged",
        "written",
        "unknown",
        "confirmed",
        "blocked",
    ):
        raise ValueError("invalid outcome")
    if not attempts or len({a.request for a in attempts}) != len(attempts):
        raise ValueError("missing or duplicate request")
    latest = None
    authorized = stages["authorized"]
    if not isinstance(authorized, list) or len(set(authorized)) != len(authorized):
        raise ValueError("unverified projection")
    previous = authorized
    for name in STAGES[1:-1]:
        ids = stages[name]
        if not isinstance(ids, list) or not _ordered_subset(ids, previous):
            raise ValueError("unverified projection")
        previous = ids
    for a in attempts:
        if (
            a.scope != scope
            or not a.request
            or type(a.success) is not bool
            or not _ordered_subset(a.ids, previous)
        ):
            raise ValueError("request outside scope")
        if a.success:
            latest = a
    if latest is None:
        raise ValueError("no successful request")
    stages = {**stages, "delivered": list(latest.ids)}
    reason = diagnose(required, stages, correct=correct)
    return dict(
        scope=scope.ref("scope"),
        snapshot=scope.ref("snapshot:" + scope.snapshot),
        request=scope.ref("request:" + latest.request),
        attempts=len(attempts),
        stages={name: [scope.ref("event:" + v) for v in ids] for name, ids in stages.items()},
        diagnosis=reason,
        action=action,
        effect=effect,
        compression=compression.record(len(authorized)),
    )
