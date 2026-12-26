import json
from pathlib import Path

import pytest

from scripts.ctx43_gateway import ContextTransport
from scripts.ctx45_format import decision_schema, grade, schema_bytes
from scripts.eval4_gateway import EvaluationGateway, EvaluationLedger


def test_dev_controls_and_numeric_integrity():
    rows = json.loads(
        (
            Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_format_v1.json"
        ).read_text(encoding="utf8")
    )
    assert len(rows) == 8
    for row in rows:
        p = {k: row[k] for k in ("action", "refs", "value")}
        assert grade(json.dumps(p), row)["passed"]
        assert not grade(json.dumps(dict(p, value=2.0)), row)["passed"]
        assert not grade(json.dumps(dict(p, refs=p["refs"][:-1])), row)["passed"]


def test_fresh_schema_fails_closed():
    a = decision_schema()
    assert a.strict and 0 < schema_bytes(a) < 650
    a.json_schema["properties"]["action"]["enum"].clear()
    assert len(decision_schema().json_schema["properties"]["action"]["enum"]) == 5


@pytest.mark.parametrize(
    "args",
    [{"extended": True}, {"reservation_fen": 1}, {"reservation_fen": 3}, {"reservation_fen": 5002}],
)
def test_strict_short_limit(tmp_path, args):
    with pytest.raises(ValueError):
        EvaluationLedger(tmp_path, short_context=True, **args)


def test_persistent_stop_and_limit(tmp_path):
    def short(n=6):
        return EvaluationLedger(tmp_path, reservation_fen=n, short_context=True)

    with short() as a, short() as b:
        for inp, out in [(6001, 160), (100, 161)]:
            with pytest.raises(ValueError):
                a.reserve("no", input_bytes=inp, max_tokens=out)
        a.reserve("a", input_bytes=6000, max_tokens=160)
        assert float(a.settle("a", input_tokens=8192, output_tokens=160)) == 0.017664
        with pytest.raises(ValueError), short(8):
            pass
        with pytest.raises(ValueError), EvaluationLedger(tmp_path) as other:
            other.reserve("conflict", input_bytes=1, max_tokens=1)
        a.stop_short()
        with pytest.raises(ValueError):
            b.reserve("after", input_bytes=1, max_tokens=1)
    with pytest.raises(ValueError), short():
        pass


def test_short_reopen_never_reclaims_unknown(tmp_path):
    for i in range(2):
        with EvaluationLedger(tmp_path, reservation_fen=4, short_context=True) as lgr:
            lgr.reserve(str(i), input_bytes=1, max_tokens=1)
    with EvaluationLedger(tmp_path, reservation_fen=4, short_context=True) as ledger:
        with pytest.raises(RuntimeError):
            ledger.reserve("more", input_bytes=1, max_tokens=1)


@pytest.mark.asyncio
async def test_no_unbounded_ask(tmp_path):
    e = EvaluationGateway(
        "ws-dev.cn-beijing.maas.aliyuncs.com", "not-a-key", tmp_path, short_context=True
    )
    with pytest.raises(ValueError):
        await e.ask("x", "text", "prompt", thinking=True)


@pytest.mark.asyncio
async def test_schema_reaches_real_gateway_request_and_counts_overhead(tmp_path):
    class Spy(ContextTransport):
        async def _metered(
            self, request_id, size, reserve, window, gateway, ctx, profile, request, report
        ):
            return request.response_schema, size

    e = Spy("ws-dev.cn-beijing.maas.aliyuncs.com", "not-a-key", tmp_path, short_context=True)
    messages = [dict(role="user", content="请返回 JSON")]
    async with e:
        schema1, a = await e.request("x", messages, window=1536, reserve=160)
        schema2, b = await e.request("y", messages, window=1536, reserve=160, strict_decision=True)
        assert schema1 is None and schema2 == decision_schema() and b - a == schema_bytes(schema2)
