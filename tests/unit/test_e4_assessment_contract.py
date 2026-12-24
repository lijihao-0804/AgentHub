"""Synthetic checks only. No dataset, driver, collector or provider is opened."""

from dataclasses import FrozenInstanceError, replace

import pytest

from packages.evaluation.assessment_contract import (
    Code,
    Collector,
    Criterion,
    Evidence,
    Issue,
    Level,
    Requirement,
    Source,
    precheck_assessment,
)

REQ = Requirement(
    "req.recovery", Source.PRODUCT, "crit.recovered", (Evidence.EXECUTION, Evidence.HEALTH)
)
HARD = Criterion(REQ.criterion_id, Level.HARD, REQ.evidence, REQ.requirement_id)
DIAG = Criterion("crit.repetition", Level.DIAGNOSTIC, (Evidence.UI_STATE,))
ACTIVE = (Collector.EXECUTION_LOG, Collector.HEALTH_PROBE)


def check(criteria=(HARD,), requirements=(REQ,), collectors=ACTIVE):
    return precheck_assessment(criteria, requirements=requirements, collectors=collectors)


@pytest.mark.parametrize("source", tuple(Source))
def test_native_binding_is_frozen_and_evidence_order_independent(source):
    report = check((replace(HARD, evidence=REQ.evidence[::-1]),), (replace(REQ, source=source),))
    assert report.ok and not report.issues
    assert report == check()
    with pytest.raises(FrozenInstanceError):
        report.issues = ()


@pytest.mark.parametrize(
    ("required", "available", "probe"),
    [
        (Evidence.HEALTH, Collector.EXECUTION_LOG, Collector.HEALTH_PROBE),
        (Evidence.UI_GEOMETRY, Collector.UI_SNAPSHOT, Collector.GEOMETRY_PROBE),
        (Evidence.PLAYBACK, Collector.ASR_TRANSCRIPT, Collector.PLAYBACK_PROBE),
        (Evidence.APPROVAL, Collector.TOOL_RECEIPT, Collector.APPROVAL_LOG),
    ],
)
def test_distinct_native_and_external_observations(required, available, probe):
    evidence = (Evidence.ANSWER, required)
    req = Requirement("req.observed", Source.PROMPT, "crit.observed", evidence)
    item = Criterion(req.criterion_id, Level.HARD, evidence, req.requirement_id)
    partial = (Collector.FINAL_ANSWER, available)
    result = check((item,), (req,), partial)
    assert not result.ok
    assert result.issues == (Issue(Code.UNCOVERED, item.criterion_id, (required,)),)
    assert check((item,), (req,), partial + (probe,)).ok


def test_diagnostic_gap_is_visible_but_cannot_be_promoted_without_a_source():
    report = check((HARD, DIAG))
    assert report.ok
    assert report.issues == (Issue(Code.UNCOVERED, DIAG.criterion_id, DIAG.evidence, False),)
    assert check((DIAG,), (), (Collector.UI_SNAPSHOT,)).ok
    promoted = replace(DIAG, level=Level.HARD)
    assert check((promoted,), (), (Collector.UI_SNAPSHOT,)).issues == (
        Issue(Code.UNBOUND, DIAG.criterion_id),
    )


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"requirement_id": None}, Code.UNBOUND),
        ({"requirement_id": "req.unknown"}, Code.UNBOUND),
        ({"criterion_id": "crit.no_repetition"}, Code.OUT_OF_SCOPE),
        ({"evidence": (Evidence.EXECUTION,)}, Code.OUT_OF_SCOPE),
        ({"evidence": REQ.evidence + (Evidence.STATE,)}, Code.OUT_OF_SCOPE),
        ({"criterion_id": "crit.x\n"}, Code.INVALID_CRITERION),
        ({"criterion_id": "crit.任意"}, Code.INVALID_CRITERION),
        ({"criterion_id": "req.recovery"}, Code.INVALID_CRITERION),
        ({"requirement_id": "req../other"}, Code.INVALID_CRITERION),
        ({"level": "DIAGNOSTIC"}, Code.INVALID_CRITERION),
        ({"evidence": ("EXECUTION", "HEALTH")}, Code.INVALID_CRITERION),
        ({"evidence": ()}, Code.INVALID_CRITERION),
        ({"evidence": REQ.evidence * 2}, Code.INVALID_CRITERION),
    ],
)
def test_untrusted_criterion_cannot_widen_or_weaken_binding(override, code):
    report = check((replace(HARD, **override),), collectors=tuple(Collector))
    assert not report.ok
    assert [issue.code for issue in report.issues] == [code]


@pytest.mark.parametrize("fake", ["HEALTH_PROBE", "anything", {"HEALTH": True}, Evidence.HEALTH])
def test_fake_collector_does_not_supply_coverage(fake):
    result = check(collectors=(Collector.EXECUTION_LOG, fake))
    assert not result.ok
    assert result.issues == (
        Issue(Code.INVALID_COLLECTOR),
        Issue(Code.UNCOVERED, HARD.criterion_id, (Evidence.HEALTH,)),
    )


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"criteria": ()}, Code.EMPTY_RUBRIC),
        ({"criteria": (HARD, replace(HARD, level=Level.DIAGNOSTIC))}, Code.DUPLICATE_CRITERION),
        ({"requirements": (REQ, replace(REQ, source=Source.SAFETY))}, Code.DUPLICATE_REQUIREMENT),
        ({"collectors": ACTIVE * 2}, Code.DUPLICATE_COLLECTOR),
        ({"requirements": (replace(REQ, source="PRODUCT"),)}, Code.INVALID_REQUIREMENT),
        ({"requirements": (replace(REQ, source="RUBRIC"),)}, Code.INVALID_REQUIREMENT),
        ({"requirements": (replace(REQ, evidence=[]),)}, Code.INVALID_REQUIREMENT),
        ({"criteria": [HARD]}, Code.INVALID_CRITERION),
        ({"collectors": None}, Code.INVALID_COLLECTOR),
        ({"requirements": {}}, Code.INVALID_REQUIREMENT),
    ],
)
def test_invalid_contract_is_blocked(kwargs, code):
    report = check(**kwargs)
    assert not report.ok
    assert code in {issue.code for issue in report.issues}
