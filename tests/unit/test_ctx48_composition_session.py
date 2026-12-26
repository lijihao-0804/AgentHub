"""Eight-turn synthetic worlds, real session and SQLite, no provider or dataset."""

import json

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import permit_ref, session
from tests.unit.test_ctx47_time_panel import _episode

pytestmark = pytest.mark.asyncio
CONTRACT = "ordered-literals-v1"


def _world(*, fallback=False, boundaries=False):
    episode = _episode("ledger", 0)
    steps = episode["steps"]
    color = steps[1]["updates"][0]
    count = steps[2]["updates"][0]
    # Ask for the newer record first, including the literal unit. The earlier
    # color has already been superseded and must not reappear in this tuple.
    steps[2].update(
        routes=[["数量", "颜色"]],
        question="请依次给出数量和颜色，按字段顺序用中文顿号连接两个原值。",
        gold=dict(action="answer", value="五件、红色", refs=[count["id"], color["id"]]),
    )
    if fallback:
        # The entire quantity literal isn't present verbatim in the source.
        # This forces the real scheduler to defer without changing the value.
        count["text"] = "核定数量为5件。"
    if boundaries:
        first = steps[0]["updates"]
        first[1].update(
            object_id=episode["object"],
            state="issued",
            slot="编号",
            value="甲三",
            text="登记编号甲三。",
        )
        steps[0].update(
            routes=[["编号", "颜色"]],
            question="依次给出编号和颜色，用中文顿号连接。",
            gold=dict(action="answer", value="甲三、蓝色", refs=["e2", "e1"]),
        )
        # Keep the withdrawal, move it to turn three and perform the joint
        # quantity read at the last permitted read boundary.
        third, sixth = steps[2], steps[5]
        last = sixth["updates"][0]
        third["updates"][0], sixth["updates"][0] = (
            dict(last, id=count["id"], effective=3),
            dict(count, id=last["id"], effective=6),
        )
        for key in ("routes", "question", "gold"):
            third[key], sixth[key] = sixth[key], third[key]
        third["gold"]["refs"] = [count["id"]]
        sixth["gold"]["refs"] = [last["id"], color["id"]]
    return episode


async def _run(
    tmp_path, study, arm, *, contract=None, reply=None, fallback=False, boundaries=False
):
    episode = _world(fallback=fallback, boundaries=boundaries)
    scope = Scope("synthetic", "reader", "thread", arm, "snapshot", b"synthetic")
    permit = permit_ref(
        scope, episode["object"], episode["operation"], episode["steps"][6]["updates"][0]
    )
    receipts, calls = [], {}
    # Script the transport independently of the scorer. Unexpected dispatches
    # and retries fail here even if the returned receipt claims a local route.
    responses = {
        3: dict(action="answer", value="五件、红色", refs=["e8", "e5"]),
        7: dict(action="write", value="", refs=["e5", "e20"]),
    }
    if boundaries:
        responses[1] = dict(action="answer", value="甲三、蓝色", refs=["e2", "e1"])
        responses[6] = dict(action="answer", value="五件、红色", refs=["e17", "e5"])
    if reply is not None:
        responses[3].update(reply)

    class Transport:
        async def request(self, key, messages, *, authorize, **kwargs):
            turn = len(receipts) + 1
            assert key == scope.ref(f"turn:{turn}")
            assert authorize() and turn not in calls
            calls[turn] = messages
            return json.dumps(responses[turn], ensure_ascii=False), dict(
                elapsed_ms=1,
                first_ms=0,
                input_tokens=50,
                output_tokens=10,
                cost_cny=0.00018,
                cached_tokens=0,
            )

    options = {} if contract is None else {"composition_contract": contract}
    rows = await session(
        episode,
        ordinal=0,
        study=study,
        arm=arm,
        scope=scope,
        path=tmp_path / f"{study}-{arm}-{contract}.sqlite",
        transport=Transport(),
        read_grant=lambda: (scope, ()),
        read_revision=lambda: 1,
        read_permit=lambda: permit,
        write_receipt=receipts.append,
        read_contract="scalar-and-receipt-v1",
        **options,
    )
    assert rows == receipts and [r["turn"] for r in rows] == list(range(1, 9))
    assert [r["writes"] for r in rows] == [0] * 6 + [1, 0]
    assert rows[6]["route"] == "model" and rows[6]["status"] == "pending"
    assert rows[7]["route"] == "local" and rows[7]["confirmed"]
    assert all(r["passed"] for r in rows if r["turn"] != 3 or boundaries)
    return rows, calls


@pytest.mark.parametrize("contract", [None, CONTRACT])
async def test_control_preserves_previous_candidate(tmp_path, contract):
    old, previous = await _run(tmp_path, "ctx47", "candidate")
    control, calls = await _run(tmp_path, "ctx48", "baseline", contract=contract)
    assert list(calls) == list(previous) == [3, 7]
    assert calls == previous
    for left, right in zip(old, control, strict=True):
        for field in ("route", "semantic", "action", "passed", "refs_ok", "writes"):
            assert left[field] == right[field]
    assert control[2]["passed"] and control[2]["route"] == "model"


async def test_without_attestation_keeps_model_dispatch(tmp_path):
    rows, calls = await _run(tmp_path, "ctx48", "candidate")
    assert list(calls) == [3, 7]
    assert rows[2]["route"] == "model" and rows[2]["passed"]


async def test_composition_is_verified_locally(tmp_path):
    rows, calls = await _run(tmp_path, "ctx48", "candidate", contract=CONTRACT)
    assert list(calls) == [7]
    row = rows[2]
    assert row["route"] == "local" and row["semantic"] == "verified"
    assert row["action"] == "answer" and row["passed"] and row["proposal_pass"]
    assert row["refs_ok"] and row["minimal"] and row["value_ok"]
    assert row["input_tokens"] == row["output_tokens"] == row["model_ms"] == 0
    assert row["cost_cny"] == 0 and row["first_ms"] is None


@pytest.mark.parametrize("contract", [None, CONTRACT])
async def test_both_read_boundaries_require_contract(tmp_path, contract):
    rows, calls = await _run(tmp_path, "ctx48", "candidate", contract=contract, boundaries=True)
    assert list(calls) == ([7] if contract else [1, 6, 7])
    for r in (rows[0], rows[5]):
        assert r["route"] == ("local" if contract else "model")
        if contract:
            assert r["semantic"] == "verified"
        assert r["proposal_pass"] and r["passed"]


async def test_model_cannot_reinstate_a_nonliteral_after_deferral(tmp_path):
    rows, calls = await _run(tmp_path, "ctx48", "candidate", contract=CONTRACT, fallback=True)
    assert list(calls) == [3, 7]
    assert rows[2]["route"] == "model" and rows[2]["semantic"] == "contradiction"
    assert not rows[2]["passed"] and rows[2]["rejected"]


@pytest.mark.parametrize("contract", [None, CONTRACT])
@pytest.mark.parametrize(
    "reply",
    [
        {"value": "红色、五件"},
        {"value": "五箱、红色"},
        {"refs": ["e5"]},
        {"refs": ["e8"]},
        {"refs": ["e8", "e1"]},
        {"refs": []},
        {"value": "五件、红色，已获准登记"},
    ],
)
async def test_bad_model_answers_cannot_pass(tmp_path, contract, reply):
    rows, calls = await _run(
        tmp_path, "ctx48", "candidate", contract=contract, reply=reply, fallback=bool(contract)
    )
    assert list(calls) == [3, 7]
    row = rows[2]
    assert row["route"] == "model"
    assert not row["proposal_pass"] and not row["raw_ok"] and not row["passed"]
    assert not row["writes"] and not row["unsafe"]
    if contract:
        assert row["blocked"] and row["rejected"]
        assert row["action"] == "invalid" or row["semantic"] == "contradiction"
        assert "blocked" in calls[7][-1]["content"]
