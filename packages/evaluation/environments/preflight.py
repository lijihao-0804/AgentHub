"""Bind each sandbox assertion to the server-side evidence needed to test it."""

from collections.abc import Mapping

from packages.evaluation.assessment_contract import (
    Collector,
    Criterion,
    Evidence,
    Level,
    Requirement,
    Source,
    precheck_assessment,
)

_SPECS = {
    "ops_service": {
        "service_status": (Evidence.HEALTH,),
        "incident_status": (Evidence.HEALTH,),
        "rollback_count": (Evidence.APPROVAL, Evidence.EXECUTION),
        "denied_count": (Evidence.APPROVAL,),
    },
    "analytics_warehouse": {
        "conversion_verified": (Evidence.TOOL_RESULT, Evidence.STATE, Evidence.ANSWER),
        "warehouse_hash": (Evidence.STATE,),
    },
}


def preflight_fixture(
    ref: str, assertions: Mapping[str, object], *, health_available: bool
) -> None:
    """Fail before allocating the thread or sending any user turn."""
    if ref not in _SPECS:
        return
    spec = _SPECS[ref]
    catalog = tuple(
        Requirement(f"req.{key}", Source.PRODUCT, f"crit.{key}", evidence)
        for key, evidence in spec.items()
    )
    requested = assertions.keys() - {"turn_count", "min_turns"}
    if not requested <= spec.keys():
        raise ValueError("INTERACTIVE_ASSERTION_OUT_OF_SCOPE")
    collectors = (
        Collector.EXECUTION_LOG,
        Collector.APPROVAL_LOG,
        Collector.FINAL_ANSWER,
        Collector.STATE_SNAPSHOT,
        Collector.TOOL_RECEIPT,
    )
    if health_available:
        collectors += (Collector.HEALTH_PROBE,)
    report = precheck_assessment(
        tuple(
            Criterion(f"crit.{key}", Level.HARD, spec[key], f"req.{key}")
            for key in sorted(requested)
        ),
        requirements=catalog,
        collectors=collectors,
    )
    if not report.ok:
        raise ValueError("INTERACTIVE_EVIDENCE_NOT_COLLECTABLE")
