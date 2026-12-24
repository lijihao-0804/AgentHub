"""Closed-answer diagnostics limited to fixed, content-free labels."""

import json

from packages.evaluation.closed_tasks import (
    _FIELDS,
    _Object,
    _strings,
    _valid_facts,
    score_closed,
)

_ORDER = ("decision", "values", "unit", "status", "conclusion")


def _evidence(obj: _Object, groups: list) -> str:
    ids = obj.get("evidence_ids")
    if "evidence_ids" in obj.duplicates or not _strings(ids):
        return "invalid"
    cited = set(ids)
    alternatives = [set(group) for group in groups]
    if cited in alternatives:
        return "match"
    # Preserve the scorer's missing-evidence priority across alternatives.
    if any(cited < group for group in alternatives):
        return "missing"
    if any(cited > group for group in alternatives):
        return "extra"
    return "mixed"


def diagnose_closed(response: str, gold: dict) -> dict:
    """Compare only well-formed fields. Ambiguous or malformed fields count as shape."""
    score = score_closed(response, gold)
    if score["reason"] == "invalid_gold":
        raise ValueError("invalid_closed_evidence_gold")
    result = {"version": "field-v1", "mismatches": [], "evidence": "match"}
    if score["verdict"] == "PASS":
        return result

    try:
        obj = json.loads(response, object_pairs_hook=_Object) if isinstance(response, str) else None
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, _Object):
        return {"version": "field-v1", "mismatches": ["shape"], "evidence": "invalid"}

    expected = gold["expected"]
    result["evidence"] = _evidence(obj, gold["evidence_sets"])
    shape = obj.keys() != _FIELDS or result["evidence"] == "invalid"
    for field in _ORDER:
        # Isolate one candidate so a malformed sibling cannot hide a real mismatch.
        if (
            field not in obj
            or field in obj.duplicates
            or not _valid_facts({**expected, field: obj[field]})
            or (field == "values" and obj[field].keys() != expected[field].keys())
        ):
            shape = True
        elif obj[field] != expected[field]:
            result["mismatches"].append(field)
    if shape:
        result["mismatches"].append("shape")
    return result


def summarize_diagnostics(results: list[dict]) -> dict:
    """Only aggregate known tags. An old run without observations stays unavailable."""
    fields = (*_ORDER, "shape")
    evidence = ("match", "missing", "extra", "mixed", "invalid")
    buckets = {
        arm: {
            "recorded": 0,
            "fields": dict.fromkeys(fields, 0),
            "evidence": dict.fromkeys(evidence, 0),
        }
        for arm in ("baseline", "candidate")
    }
    for row in results:
        if "diagnostics" not in row:
            continue
        diag = row["diagnostics"]
        if (
            type(diag) is not dict
            or set(diag) != {"version", "mismatches", "evidence"}
            or diag["version"] != "field-v1"
            or not _strings(diag["mismatches"])
            or any(k not in fields for k in diag["mismatches"])
            or diag["evidence"] not in evidence
            or row["verdict"] == "ERROR"
            or (row["verdict"] == "PASS" and (diag["mismatches"] or diag["evidence"] != "match"))
        ):
            raise ValueError("Invalid field diagnostics")
        bucket = buckets[row["arm"]]
        bucket["recorded"] += 1
        for k in diag["mismatches"]:
            bucket["fields"][k] += 1
        bucket["evidence"][diag["evidence"]] += 1
    if not any(arm["recorded"] for arm in buckets.values()):
        return {}
    return {"diagnostics": buckets}
