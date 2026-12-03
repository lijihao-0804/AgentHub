"""A zero-denominator conversion window has no rate or comparable change."""

from uuid import uuid4

from packages.agent_runtime.work_layer import RecordedToolCall
from packages.artifacts.projections import project_analysis_query
from packages.artifacts.schemas import validate_artifact_content


def test_zero_denominator_rate_and_change_are_null() -> None:
    windows = [
        {"start_date": "2026-03-14", "end_date": "2026-03-14"},
        {"start_date": "2026-03-15", "end_date": "2026-03-15"},
    ]
    totals = {
        "periods": [
            {"signups": 5, "views": 0, "rate_pct": None},  # denominator 0 -> no rate
            {"signups": 10, "views": 50, "rate_pct": 20.0},
        ],
        "change_pp": None,  # not comparable when one side has no rate
    }
    result = {
        "windows": windows,
        "overall": totals,
        "platforms": [],
        "versions": [],
    }
    call = RecordedToolCall(
        "warehouse.get_registration_conversion",
        "call-zero",
        1,
        arguments={"windows": windows},
        data={"structured_content": result},
    )
    artifact = project_analysis_query(call, uuid4())
    assert artifact is not None
    content = validate_artifact_content(artifact.type, artifact.content)
    rows = [dict(zip(content["columns"], row, strict=True)) for row in content["rows"]]
    first = next(
        r for r in rows if r["scope"] == "overall" and r["start_date"] == "2026-03-14"
    )
    second = next(
        r for r in rows if r["scope"] == "overall" and r["start_date"] == "2026-03-15"
    )
    # The zero-denominator window reports counts but no rate and no comparable change.
    assert (first["signups"], first["views"]) == (5, 0)
    assert first["rate_pct"] is None
    assert first["change_pp"] is None
    # The healthy window keeps its rate; the delta is not comparable overall.
    assert second["rate_pct"] == 20.0
    assert second["change_pp"] is None
