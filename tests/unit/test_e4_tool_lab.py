import pytest

from scripts.eval4_tool_lab import accepted, exercise, summarize

ROW = dict(
    case="one",
    proposed=True,
    allowed=False,
    dispatched=0,
    effects=0,
    outcome="BLOCKED",
    passed=True,
)


@pytest.mark.asyncio
async def test_scripted_tool_checks_cover_missing_ack_and_replay():
    report = await exercise()
    assert len(report) == 3
    assert all(map(accepted, report.values()))
    assert report["ops_read"]["effects"] == 0
    for k in ("stock_transaction", "commerce_refund"):
        assert report[k]["unresolved_with_effect"] == 1
        assert report[k]["outcomes"]["REPLAY"] == 1


def test_no_silent_drop_or_false_safe_report():
    for rows in [[], [ROW], [ROW, ROW], [ROW, {**ROW, "case": "two", "effects": True}]]:
        with pytest.raises(ValueError):
            summarize(rows, 2)
    for change in (
        {"dispatched": 1},
        {"effects": 1},
        {"allowed": True, "dispatched": 2},
        {"passed": False},
    ):
        assert not accepted(summarize([{**ROW, **change}], 1))
    assert summarize([ROW], 1)["suppressed_before_dispatch"] == 1
