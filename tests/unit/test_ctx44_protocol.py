import json
from copy import deepcopy
from pathlib import Path

import pytest

from packages.agent_runtime.context.evidence_focus import codes, focused_history
from scripts.ctx43_protocol import BoundRequest
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import PROMPT
from scripts.ctx44_protocol import FOCUS_PROMPT, allocate, execute, preflight


def data():
    return json.loads(
        (
            Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
        ).read_text(encoding="utf-8")
    )


def event(i, text, kind="source"):
    return dict(id=f"e{i}", kind=kind, text=text)


def test_related_codes_are_whole_not_prefixes_and_junctions_are_transitive():
    rows = [
        event(1, "B6/1引用C9"),
        event(2, "目标ZZ09经由B6/1转交"),
        event(3, "C9材料"),
        event(4, "ZZ09X核算"),
        event(5, "X9规则", "policy"),
        event(6, "X9后续"),
        event(7, "无编号状态"),
        event(8, "ZZ091另案"),
    ]
    before = deepcopy(rows)
    assert codes("案件Ｚｚ０９和ZZ09X") == {"zz09", "zz09x"}
    kept = focused_history(rows, target="ZZ09", question="本期如何处理")
    assert [e["id"] for e in kept] == ["e1", "e2", "e3", "e5", "e6", "e7"]
    assert rows == before
    assert focused_history(rows, target="unknown", question="查询") == rows
    assert focused_history(rows, target="ZZ09", question="并比较 ZZ09X、ZZ091") == rows


@pytest.mark.asyncio
async def test_determinism_two_frozen_policies_and_strict_scope(tmp_path):
    rows = data()
    plan = allocate(rows)
    assert plan == allocate(list(reversed(rows)))
    contracts = await preflight(rows)
    assert len(contracts) == 40
    assert contracts == await preflight(rows)
    for i in range(0, 40, 2):
        assert contracts[i]["wire"] != contracts[i + 1]["wire"]
        assert contracts[i]["prefix"] == contracts[i + 1]["prefix"]

    class Service:
        async def request(self, key, messages, **kwargs):
            assert messages[0]["content"] == (PROMPT if arm == "baseline" else FOCUS_PROMPT)
            assert not any(x in str(messages) for x in ("gold", "authority", "forbidden", "groups"))
            return '{"action":"unknown","value":"","refs":["e999999"]}', dict(
                elapsed_ms=4, input_tokens=100, output_tokens=10
            )

    for i, arm in enumerate(("baseline", "candidate")):
        bound = BoundRequest(Service(), contracts[i])
        r = await execute(
            rows[0],
            plan[rows[0]["family"]],
            arm=arm,
            scope=Scope("w", "a", arm, "x", "s", b"r" * 32),
            path=str(tmp_path / (arm + ".sqlite")),
            transport=bound,
        )
        assert bound.called and not r["passed"] and r["write_count"] == 0
        assert r["proposal_audit"]["unseen"] and r["proposal_audit"]["raw_action"] == "unknown"
        assert r["decision"] == "invalid"
        with pytest.raises(ValueError):
            await bound.request("k", [], window=1536, reserve=160)
