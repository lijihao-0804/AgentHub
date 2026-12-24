"""Pure checks for one logical write. No I/O, approval, scheduling or retry.

The adapter owns policy, clock (integer UTC milliseconds), authenticated identity
and snapshots. Build the proposal and actual dispatch from independently observed
arguments using canonical_json_hash. Never accept bindings or facts from a model.
Recheck at the write boundary under the tool's lock or revision guard.
"""

import operator
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from enum import Enum
from types import MappingProxyType
from typing import Literal

from packages.approvals.contracts import ApprovalExecutionStatus
from packages.mcp.client import DispatchState
from packages.tools.actions import ActionExecutionResult, ActionExecutionStatus

type Condition = tuple[str, Literal["==", "!=", "<", "<=", ">", ">="], int | bool]
type Conditions = tuple[Condition, ...] | list[Condition]
_OPS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


def _label(value: object) -> bool:
    return type(value) is str and bool(value) and value.strip() == value


def _time(value: object) -> bool:
    return type(value) is int and value >= 0


@dataclass(frozen=True, slots=True)
class Action:
    subject: str
    workspace_id: str
    version: str
    task_id: str
    target: str
    action: str
    logical_action_id: str
    arguments_hash: str

    def __post_init__(self) -> None:
        if not all(_label(getattr(self, f.name)) for f in fields(self)) or not re.fullmatch(
            "[0-9a-f]{64}", self.arguments_hash
        ):
            raise ValueError("Invalid action binding")


@dataclass(frozen=True, slots=True)
class Evidence:
    """Trusted snapshot. Use the earliest expiry of all contributing sources."""

    action: Action
    observed_at: int
    expires_at: int
    facts: Mapping[str, int | bool]

    def __post_init__(self) -> None:
        # The source may reuse its live state dictionary after this observation.
        facts = dict(self.facts) if type(self.facts) in (dict, MappingProxyType) else {}
        object.__setattr__(self, "facts", MappingProxyType(facts))


class Decision(Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    UNKNOWN = "UNKNOWN"

    def __bool__(self) -> bool:
        return self is Decision.ALLOW


@dataclass(frozen=True, slots=True)
class Check:
    proposal: Action
    decision: Decision
    checked_at: int
    expires_at: int

    def __bool__(self) -> bool:
        return self.decision is Decision.ALLOW


def _evaluate(
    action: Action,
    conditions: Conditions,
    evidence: Evidence | None,
    now: int,
) -> Decision:
    if type(evidence) is not Evidence or not _time(now):
        return Decision.UNKNOWN
    if type(evidence.action) is not Action or action != evidence.action:
        return Decision.DENY
    if not (
        _time(evidence.observed_at)
        and _time(evidence.expires_at)
        and evidence.observed_at <= now < evidence.expires_at
        and all(_label(key) for key in evidence.facts)
        and type(conditions) in (tuple, list)
        and conditions
    ):
        return Decision.UNKNOWN
    decision = Decision.ALLOW
    for condition in conditions:
        if type(condition) is not tuple or len(condition) != 3:
            decision = Decision.UNKNOWN
            continue
        key, op, expected = condition
        if not (_label(key) and type(op) is str and op in _OPS):
            decision = Decision.UNKNOWN
            continue
        value = evidence.facts.get(key)
        if (
            type(value) is not type(expected)
            or type(value) not in (int, bool)
            or (type(value) is bool and op not in ("==", "!="))
        ):
            decision = Decision.UNKNOWN
        elif not _OPS[op](value, expected):
            return Decision.DENY
    return decision


def precheck(
    expected: Action,
    proposal: Action,
    conditions: Conditions,
    evidence: Evidence | None,
    *,
    now: int,
) -> Check:
    """Only ALLOW permits dispatch. A known false conjunct dominates missing facts."""
    if type(expected) is not Action or type(proposal) is not Action or expected != proposal:
        return Check(proposal, Decision.DENY, now, 0)
    decision = _evaluate(expected, conditions, evidence, now)
    expires = evidence.expires_at if decision is Decision.ALLOW and evidence is not None else 0
    return Check(proposal, decision, now, expires)


@dataclass(frozen=True, slots=True)
class Dispatch:
    """Trusted transport observation. A missing record is not NOT_DISPATCHED."""

    state: DispatchState
    action: Action | None = None
    sent_at: int | None = None
    result: ActionExecutionResult | None = None


@dataclass(frozen=True, slots=True)
class Verification:
    dispatch: DispatchState
    authorized: bool | None
    outcome: ApprovalExecutionStatus
    effect_matches: bool | None

    def __bool__(self) -> bool:
        return self.authorized is True and self.outcome is ApprovalExecutionStatus.SUCCEEDED


def verify(
    check: Check,
    dispatch: Dispatch | None,
    effects: Conditions = (),
    evidence: Evidence | None = None,
    *,
    now: int,
) -> Verification:
    """Compare the physical send and an independent, later action-specific receipt.

    A successful return without confirmed effects is unresolved. A mismatch
    does not prove that no external write occurred. Never retry an unknown.
    """
    unknown = ApprovalExecutionStatus.UNKNOWN_OUTCOME
    if type(dispatch) is not Dispatch or type(dispatch.state) is not DispatchState:
        return Verification(DispatchState.MAYBE_DISPATCHED, None, unknown, None)
    state = dispatch.state
    if state is DispatchState.NOT_DISPATCHED:
        if dispatch.sent_at is not None or dispatch.result is not None or evidence is not None:
            return Verification(DispatchState.MAYBE_DISPATCHED, None, unknown, None)
        return Verification(state, None, ApprovalExecutionStatus.NOT_STARTED, None)
    sent = dispatch.sent_at
    if (
        type(check) is not Check
        or type(dispatch.action) is not Action
        or not _time(sent)
        or not _time(now)
        or sent > now
    ):
        return Verification(state, None, unknown, None)
    authorized = (
        bool(check)
        and check.proposal == dispatch.action
        and (check.checked_at <= sent < check.expires_at)
    )
    result = dispatch.result
    if state is not DispatchState.DEFINITE_RESPONSE or type(result) is not ActionExecutionResult:
        return Verification(state, authorized, unknown, None)
    # The observed send contradicts any claim of simulation or non-dispatch.
    # Keep the same ambiguity boundary as WriteDispatchFence.classify.
    if result.failure_code in ("ACTION_NOT_DISPATCHED", "ACTION_SIMULATED"):
        return Verification(state, authorized, unknown, None)
    if result.status is ActionExecutionStatus.FAILED and evidence is None:
        return Verification(state, authorized, ApprovalExecutionStatus.FAILED, None)
    if (
        result.status is not ActionExecutionStatus.SUCCEEDED
        or result.failure_code is not None
        or type(evidence) is not Evidence
        or type(evidence.action) is not Action
        or evidence.action != dispatch.action
        or not _time(evidence.observed_at)
        or evidence.observed_at <= sent
    ):
        return Verification(state, authorized, unknown, None)
    effect = _evaluate(dispatch.action, effects, evidence, now)
    if effect is Decision.UNKNOWN:
        return Verification(state, authorized, unknown, None)
    matched = effect is Decision.ALLOW
    return Verification(
        state, authorized, ApprovalExecutionStatus.SUCCEEDED if matched else unknown, matched
    )
