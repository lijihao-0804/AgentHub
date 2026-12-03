"""The persisted metric artifact matches an independent SQL aggregation."""

from uuid import uuid4

from apps.warehouse_mcp.warehouse import Warehouse
from packages.agent_runtime.work_layer import RecordedToolCall
from packages.artifacts.projections import project_analysis_query
from packages.artifacts.schemas import validate_artifact_content


def test_registration_conversion_artifact_matches_independent_sql(tmp_path) -> None:
    warehouse = Warehouse(tmp_path / "wh.sqlite3")
    warehouse.build()
    start, end = "2026-01-01", "2026-12-31"
    args = {"windows": [{"start_date": start, "end_date": end}]}
    result = warehouse.registration_conversion(**args)

    # Independent aggregation straight from the raw tables — no reliance on the
    # tool's own arithmetic.
    independent = warehouse.query(
        "SELECT "
        f"(SELECT count(*) FROM signups WHERE date(signed_up_at) BETWEEN '{start}' AND '{end}'), "
        f"(SELECT count(*) FROM signup_page_views WHERE date(viewed_at) "
        f"BETWEEN '{start}' AND '{end}')",
        1,
    )["rows"][0]
    numerator, denominator = int(independent[0]), int(independent[1])

    call = RecordedToolCall(
        "warehouse.get_registration_conversion",
        "call-parity",
        1,
        arguments=args,
        data={"structured_content": result},
    )
    artifact = project_analysis_query(call, uuid4())
    assert artifact is not None
    content = validate_artifact_content(artifact.type, artifact.content)
    overall = next(
        dict(zip(content["columns"], row, strict=True))
        for row in content["rows"]
        if dict(zip(content["columns"], row, strict=True))["scope"] == "overall"
    )
    assert (overall["signups"], overall["views"]) == (numerator, denominator)
    if denominator == 0:
        assert overall["rate_pct"] is None  # not comparable
    else:
        assert abs(overall["rate_pct"] - 100.0 * numerator / denominator) < 1e-6
    # A single window has no second period to compare, so no pp delta.
    assert overall["change_pp"] is None
