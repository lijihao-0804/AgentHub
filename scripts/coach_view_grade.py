"""Offline teaching-view selection metrics for the 30-question development set.

Give the selector only the question and optional page from coach_view_cases.
Join its final response to the opaque case id locally. Supply explicit None
for a response with no view. Never pass labels or prompts to score().

Only unique, valid responses contribute to the four selection counts. Missing
counts absent ids, duplicates counts excess rows, and invalid counts all
excluded rows (including every copy of a repeated id). Diagnostic counts can
overlap. Accuracy is conditional on scored responses. Only a complete, perfect
development batch passes. No claim about held-out performance, answer quality,
stream delivery, model provenance or authorization follows from these metrics.
"""

import re
from collections import Counter

from pydantic import ValidationError

from packages.agent_templates.teaching import CATALOG_HASH, TeachingView
from packages.core.canonical.json_hash import canonical_json_hash
from scripts.coach_view_cases import cases

_FIELDS = {"id", "final_output", "teaching_view"}
# Diagnostic only. A marker anywhere in a final answer (even truncated or
# quoted) is evidence of exposure. It never supplies or changes the selection.
_CONTROL = re.compile(r"\[\[\s*view\s*:", re.IGNORECASE)


def score(rows: list[dict]) -> dict:
    """Score a subset or the full dev batch, returning aggregate data only."""
    samples = cases()
    gold = {case["id"]: case for case in samples}
    valid_batch = type(rows) is list and bool(rows)
    if not valid_batch:
        rows = []
    ids = Counter(row["id"] for row in rows if type(row) is dict and type(row.get("id")) is str)
    errors = Counter()
    results = Counter()
    for row in rows:
        if type(row) is not dict or set(row) != _FIELDS or type(row["id"]) is not str:
            errors["malformed"] += 1
            continue
        key = row["id"]
        output = row["final_output"]
        raw = row["teaching_view"]
        if key not in gold:
            errors["unknown"] += 1
            continue
        if type(output) is not str or not any(c.isprintable() and not c.isspace() for c in output):
            errors["malformed"] += 1
            continue
        leaked = _CONTROL.search(output) is not None
        if leaked:
            errors["control_leaks"] += 1
        view = None
        if raw is not None:
            if type(raw) is not dict:
                errors["invalid_views"] += 1
                continue
            try:
                view = TeachingView.model_validate(raw)
            except ValidationError:
                errors["invalid_views"] += 1
                continue
        if leaked or ids[key] != 1:
            continue

        expected = gold[key]["expected"]
        page = gold[key]["problem_id"]
        if view is not None and page is not None and view.problem_id != page:
            errors["page_mismatches"] += 1
        if view is None:
            results["correct" if expected is None else "missed"] += 1
        elif expected is None:
            results["unexpected"] += 1
        elif view.kind != expected:
            results["wrong"] += 1
        else:
            results["correct"] += 1

    scored = results.total()
    complete = valid_batch and scored == len(rows) == len(gold)
    return {
        "split": "dev",
        "grader_version": "coach-view-v1",
        "catalog_hash": CATALOG_HASH,
        "cases_hash": canonical_json_hash(samples),
        "planned": len(gold),
        "total": len(rows),
        "scored": scored,
        "missing": len(gold.keys() - ids.keys()),
        "duplicates": sum(count - 1 for count in ids.values()),
        "invalid": len(rows) - scored,
        "errors": dict(errors) if valid_batch else {"invalid_batch": 1},
        "correct": results["correct"],
        "missed": results["missed"],
        "wrong": results["wrong"],
        "unexpected": results["unexpected"],
        "accuracy": results["correct"] / scored if scored else None,
        "complete": complete,
        "passed": complete and results["correct"] == scored and not errors,
    }
