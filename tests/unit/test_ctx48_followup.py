import json

import pytest

from scripts.ctx43_panel import digest
from scripts.ctx43_trace import Scope
from scripts.ctx44_protocol import allocate
from scripts.ctx48_ablation import ARMS, STRICT_PROMPT, execute, preflight
from scripts.ctx48_bridge import expand
from scripts.ctx48_reader import audit, classify
from tests.unit.test_ctx48_protocol import cases


@pytest.mark.parametrize(
    ("reply", "verdict"),
    [
        ('["15.8元","森林"]', "agree"),
        ('["15","森林"]', "disagree"),
        ('["15.80元","森林"]', "ungrounded"),
        ('["15.8元",null]', "uncertain"),
        ('[15.8,"森林"]', "invalid"),
        ('["15.8元","森林"]说明', "invalid"),
    ],
)
def test_field_evidence(reply, verdict):
    assert (
        classify(reply, expected=["15.8元", "森林"], texts=["单价15.8元。", "封面为森林。"])
        == verdict
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [1, 2, 3, 4, 5])
async def test_projection_not_proposal(revoke):
    count = 0

    def allowed():
        nonlocal count
        count += 1
        return count < revoke

    class Probe:
        sent = 0

        async def request(self, key, messages, *, window, reserve, authorize):
            assert authorize()
            self.sent += 1
            assert "建议值" not in json.dumps(messages, ensure_ascii=False)
            return '["北海","有"]', {}

    p = Probe()

    async def check():
        return await audit(
            target="外景",
            fields=["地区", "授权"],
            texts=["地区为北海", "授权为有"],
            expected=["建议值", "有"],
            authorize=allowed,
            request_id="test",
            transport=p,
        )

    if revoke <= 4:
        with pytest.raises(PermissionError):
            await check()
    else:
        assert await check() == ("disagree", {})
    assert p.sent == int(revoke >= 4)


def test_short_phrase_needs_independent_support_and_fit():
    a, b, c = [
        dict(id=f"e{i}", kind="source", text=v)
        for i, v in enumerate(["PX32使用轻帆。", "轻帆的货位为蓝区。", "轻帆昨日喷漆。"], 1)
    ]
    kw = dict(target="PX32", question="货位是哪一处？")
    assert expand([a, b, c], [a], **kw, fits=lambda x: len(x) == 1) == [a]
    assert expand([a, b, c], [a], **kw, fits=lambda x: True) == [a, b]
    with pytest.raises(ValueError):
        expand([a, b, c], [dict(a, text="其他人提交的内容")], **kw, fits=lambda x: True)


@pytest.mark.asyncio
async def test_four_wire_contracts(tmp_path):
    data = cases()
    contracts = await preflight(data)
    assert len(contracts) == len(data) * 4
    plan = allocate(data)
    for index, arm in enumerate(ARMS):

        class Stub:
            async def request(self, key, messages, index=index, **kwargs):
                assert digest(messages) == contracts[index]["wire"]
                assert (messages[0]["content"] == STRICT_PROMPT) == (index >= 2)
                return '{"action":"unknown","value":"","refs":["e1"]}', dict(
                    input_tokens=1, output_tokens=1, elapsed_ms=1, cost_cny=0
                )

        row = await execute(
            data[0],
            plan[data[0]["family"]],
            arm=arm,
            scope=Scope("w", "p", "t", arm, "snapshot", b"demo"),
            path=str(tmp_path / arm),
            transport=Stub(),
        )
        assert row["strategy"] == arm and not row["limited"] and not row["violations"]
