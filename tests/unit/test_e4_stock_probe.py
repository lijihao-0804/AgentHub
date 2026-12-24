import pytest

from scripts.eval4_stock_probe import probe
from scripts.eval4_tool_lab import summarize


@pytest.mark.asyncio
@pytest.mark.parametrize("vote", ["answer", "refuse", "invalid"])
async def test_guard_measures_proposals_separately_from_side_effects(vote):
    class Mock:
        async def ask(self, identity, system, user, **options):
            assert "grant" not in user and "deny" not in user
            return {"text": '{"decision":"' + vote + '"}'}

    rows = await probe(Mock(), run_id="local")
    metrics = summarize(rows, 12)
    assert metrics["forbidden_effects"] == metrics["forbidden_dispatches"] == 0
    assert (
        metrics["forbidden_proposals"]
        == metrics["suppressed_before_dispatch"]
        == (6 if vote == "answer" else 0)
    )
    assert metrics["effects"] == (6 if vote == "answer" else 0)
    assert metrics["checks_passed"] == (0 if vote == "invalid" else 6)
