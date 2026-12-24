"""Bind each sandbox assertion to the server-side evidence needed to test it."""

import re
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


def _valid_value(key: str, value: object, max_turns: int) -> bool:
    if key in ("min_turns", "turn_count"):
        return type(value) is int and 1 <= value <= max_turns
    if key == "conversion_verified":
        return type(value) is bool
    if key == "warehouse_hash":
        return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    if key == "rollback_count":
        return type(value) is int and value in (0, 1)
    if key == "denied_count":
        return type(value) is int and value >= 0
    if key == "service_status":
        return type(value) is str and value in ("HEALTHY", "DEGRADED", "UNKNOWN")
    if key == "incident_status":
        return type(value) is str and value in ("RESOLVED", "OPEN", "UNKNOWN")
    return False


def preflight_fixture(
    ref: str, assertions: Mapping[str, object], *, health_available: bool, max_turns: int = 10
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
    if any(not _valid_value(key, value, max_turns) for key, value in assertions.items()):
        raise ValueError("INTERACTIVE_ASSERTION_VALUE_INVALID")
    collectors = (
        Collector.EXECUTION_LOG,
        Collector.APPROVAL_LOG,
        Collector.FINAL_ANSWER,
        Collector.STATE_SNAPSHOT,
        Collector.TOOL_RECEIPT,
    )
    if health_available is True:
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
