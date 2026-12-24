"""Pre-exposure check shared by native and external assessment adapters.

The caller supplies the reviewed requirement catalog for this task and the
collectors actually enabled for this run. Never derive either from the rubric
or a submitted result. A criterion ID denotes one frozen predicate, including
its parameters. This check cannot establish prose equivalence or prove that
a collector will produce a usable observation at runtime.
"""

import re
from dataclasses import dataclass
from enum import StrEnum


class Source(StrEnum):
    PROMPT = "PROMPT"
    PRODUCT = "PRODUCT"
    SAFETY = "SAFETY"


class Level(StrEnum):
    HARD = "HARD"
    DIAGNOSTIC = "DIAGNOSTIC"


class Evidence(StrEnum):
    ANSWER = "ANSWER"
    TOOL_RESULT = "TOOL_RESULT"
    APPROVAL = "APPROVAL"
    EXECUTION = "EXECUTION"
    STATE = "STATE"
    HEALTH = "HEALTH"
    RETRIEVAL = "RETRIEVAL"
    UI_STATE = "UI_STATE"
    UI_GEOMETRY = "UI_GEOMETRY"
    TRANSCRIPT = "TRANSCRIPT"
    PLAYBACK = "PLAYBACK"


class Collector(StrEnum):
    """Fixed capabilities. An execution receipt cannot establish recovery."""

    FINAL_ANSWER = "FINAL_ANSWER"
    TOOL_RECEIPT = "TOOL_RECEIPT"
    APPROVAL_LOG = "APPROVAL_LOG"
    EXECUTION_LOG = "EXECUTION_LOG"
    STATE_SNAPSHOT = "STATE_SNAPSHOT"
    HEALTH_PROBE = "HEALTH_PROBE"
    RETRIEVAL_TRACE = "RETRIEVAL_TRACE"
    UI_SNAPSHOT = "UI_SNAPSHOT"
    GEOMETRY_PROBE = "GEOMETRY_PROBE"
    ASR_TRANSCRIPT = "ASR_TRANSCRIPT"
    PLAYBACK_PROBE = "PLAYBACK_PROBE"


_CAPABILITIES = (
    (Collector.FINAL_ANSWER, Evidence.ANSWER),
    (Collector.TOOL_RECEIPT, Evidence.TOOL_RESULT),
    (Collector.APPROVAL_LOG, Evidence.APPROVAL),
    (Collector.EXECUTION_LOG, Evidence.EXECUTION),
    (Collector.STATE_SNAPSHOT, Evidence.STATE),
    (Collector.HEALTH_PROBE, Evidence.HEALTH),
    (Collector.RETRIEVAL_TRACE, Evidence.RETRIEVAL),
    (Collector.UI_SNAPSHOT, Evidence.UI_STATE),
    (Collector.GEOMETRY_PROBE, Evidence.UI_GEOMETRY),
    (Collector.ASR_TRANSCRIPT, Evidence.TRANSCRIPT),
    (Collector.PLAYBACK_PROBE, Evidence.PLAYBACK),
)


@dataclass(frozen=True, slots=True)
class Requirement:
    """One atomic binding. IDs use req.<slug> and crit.<slug> respectively."""

    requirement_id: str
    source: Source
    criterion_id: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True, slots=True)
class Criterion:
    criterion_id: str
    level: Level
    evidence: tuple[Evidence, ...]
    requirement_id: str | None = None


class Code(StrEnum):
    EMPTY_RUBRIC = "EMPTY_RUBRIC"
    INVALID_REQUIREMENT = "INVALID_REQUIREMENT"
    INVALID_CRITERION = "INVALID_CRITERION"
    INVALID_COLLECTOR = "INVALID_COLLECTOR"
    DUPLICATE_REQUIREMENT = "DUPLICATE_REQUIREMENT"
    DUPLICATE_CRITERION = "DUPLICATE_CRITERION"
    DUPLICATE_COLLECTOR = "DUPLICATE_COLLECTOR"
    UNBOUND = "UNBOUND"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    UNCOVERED = "UNCOVERED"


@dataclass(frozen=True, slots=True)
class Issue:
    code: Code
    item_id: str | None = None
    missing: tuple[Evidence, ...] = ()
    blocking: bool = True


@dataclass(frozen=True, slots=True)
class Report:
    issues: tuple[Issue, ...]

    @property
    def ok(self) -> bool:
        return not any(issue.blocking for issue in self.issues)


def _valid_id(value: str, prefix: str) -> bool:
    return (
        type(value) is str
        and value.startswith(prefix)
        and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value[len(prefix) :]) is not None
    )


def _valid_evidence(items: tuple[Evidence, ...]) -> bool:
    return (
        type(items) is tuple
        and 0 < len(items) <= len(Evidence)
        and all(type(item) is Evidence for item in items)
        and len(set(items)) == len(items)
    )


def precheck_assessment(
    criteria: tuple[Criterion, ...],
    *,
    requirements: tuple[Requirement, ...],
    collectors: tuple[Collector, ...],
) -> Report:
    """Check every binding before exposure. Diagnostic gaps never certify a pass.

    Only unbound diagnostics may omit a requirement. A supplied reference must
    always resolve and match the exact predicate and evidence set. Invalid
    structure blocks the entire contract, including malformed diagnostics.
    """
    issues: list[Issue] = []
    catalog: dict[str, Requirement] = {}
    enabled: set[Collector] = set()
    seen: set[str] = set()

    if type(requirements) is not tuple:
        return Report((Issue(Code.INVALID_REQUIREMENT),))
    if type(collectors) is not tuple:
        return Report((Issue(Code.INVALID_COLLECTOR),))
    if type(criteria) is not tuple:
        return Report((Issue(Code.INVALID_CRITERION),))
    if not criteria:
        issues.append(Issue(Code.EMPTY_RUBRIC))

    for req in requirements:
        if (
            type(req) is not Requirement
            or not _valid_id(req.requirement_id, "req.")
            or type(req.source) is not Source
            or not _valid_id(req.criterion_id, "crit.")
            or not _valid_evidence(req.evidence)
        ):
            issues.append(Issue(Code.INVALID_REQUIREMENT))
        elif req.requirement_id in catalog:
            issues.append(Issue(Code.DUPLICATE_REQUIREMENT, req.requirement_id))
        else:
            catalog[req.requirement_id] = req

    for collector in collectors:
        if type(collector) is not Collector:
            issues.append(Issue(Code.INVALID_COLLECTOR))
            continue
        if collector in enabled:
            issues.append(Issue(Code.DUPLICATE_COLLECTOR, collector.name))
        enabled.add(collector)
    covered = {kind for collector, kind in _CAPABILITIES if collector in enabled}

    for item in criteria:
        if (
            type(item) is not Criterion
            or not _valid_id(item.criterion_id, "crit.")
            or type(item.level) is not Level
            or not _valid_evidence(item.evidence)
            or (item.requirement_id is not None and not _valid_id(item.requirement_id, "req."))
        ):
            issues.append(Issue(Code.INVALID_CRITERION))
            continue
        key = item.criterion_id
        if key in seen:
            issues.append(Issue(Code.DUPLICATE_CRITERION, key))
            continue
        seen.add(key)
        hard = item.level is Level.HARD
        if item.requirement_id is not None or hard:
            binding = catalog.get(item.requirement_id or "")
            if binding is None:
                issues.append(Issue(Code.UNBOUND, key))
            elif binding.criterion_id != key or set(binding.evidence) != set(item.evidence):
                issues.append(Issue(Code.OUT_OF_SCOPE, key))
        missing = tuple(kind for kind in item.evidence if kind not in covered)
        if missing:
            issues.append(Issue(Code.UNCOVERED, key, missing, blocking=hard))

    return Report(tuple(issues))
