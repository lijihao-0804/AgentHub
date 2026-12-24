"""Numerical scope must survive the actual speech queue and transcript."""

import pytest

from tests.unit.test_voice_generalization_v2 import turn

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("question", "draft", "wrong"),
    [
        ("请计算负三除以六", "结果是负零点五，也就是50%。", "50%"),
        ("请计算七除以四", "计算结果是一点七五，保留两位小数。", None),
        ("请计算一除以四", "最终结果是零点二五，也等于75%。", "75%"),
        ("请计算一除以四", "最终结果是零点二五，也等于25%。", None),
        ("请计算一除以四", "最终结果是零点五，这种说法不正确。", None),
    ],
)
async def test_verifiable_equivalence_is_checked_before_any_soft_pause(question, draft, wrong):
    p = await turn(question, reply=draft)
    assert p.stats.computed_check
    assert p.stats.fact_corrected == (wrong is not None)
    assert p.stats.script_matched
    assert p.stats.tts_started == p.stats.tts_finished == 1
    updates = [e["text"] for e in p.events if isinstance(e, dict) and e.get("type") == "answer"]
    assert updates == p.spoken
    if wrong:
        assert wrong not in repr(p.events)
        assert p.spoken[0].startswith("精确结果")
    else:
        assert p.spoken == [draft]
