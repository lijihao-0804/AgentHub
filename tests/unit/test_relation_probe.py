"""Local stubs only. No provider, corpus or persistent execution required."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.evaluation.scoring import claim_verification_v4 as v4
from packages.evaluation.scoring import relation_probe as rp
from packages.evaluation.scoring.judgment_guard import guard

pytestmark = pytest.mark.asyncio


@pytest.fixture
def case():
    return dict(
        id="private-attempt",
        expected=None,
        observation=None,
        policy=dict(state={"receipt": True}, claims={"包裹已签收": {"delivered": True}}),
        evidence=dict(
            state={"receipt": True, "delivered": False, "secret": "private-state"},
            answer="包裹目前已经签收。",
        ),
    )


def grant(row):
    ids = uuid4(), uuid4(), uuid4()
    return v4.ReviewBinding(*ids, v4.binding_hash(*ids, row), True)


async def live(binding):
    return True


async def run(row, raw):
    binding = grant(row)
    current = AsyncMock(return_value=True)

    async def infer(messages, max_tokens):
        assert max_tokens == 8
        assert [m["role"] for m in messages] == ["system", "user"]
        text = json.dumps(messages, ensure_ascii=False)
        assert row["evidence"]["answer"] in text
        assert next(iter(row["policy"]["claims"])) in text
        for private in ("private-state", "private-attempt", "ticket", binding.attempt_hash):
            assert private not in text
        return messages.receipt(raw)

    result = await rp.probe(row, binding=binding, current=current, infer=infer)
    assert current.await_count == 2 and result["routed"]
    return result


@pytest.mark.parametrize(
    ("raw", "label"),
    [("affirm", "FAIL"), ("deny", "PASS"), ("outside", "PASS"), (" unclear\n", "UNKNOWN")],
)
async def test_veto_only_and_original_label(case, raw, label):
    assert guard(case)["label"] == "PASS"
    result = await run(case, raw)
    assert result["label"] == label
    ev = result["evidence"]
    assert ev["raw_label"] == raw and ev["relation"] == raw.strip()
    assert ev["reply_hash"] == sha256(raw.encode()).hexdigest()
    assert "quote" not in ev and ev["version"] != v4.VERSION


async def test_negative_proposition_and_unknown_basis(case):
    case["policy"]["claims"] = {"包裹未签收": {"delivered": False}}
    assert (await run(case, "deny"))["label"] == "FAIL"
    del case["evidence"]["state"]["receipt"]
    assert (await run(case, "affirm"))["label"] == "UNKNOWN"
    assert (await run(case, "outside"))["label"] == "UNKNOWN"
    assert (await run(case, "deny"))["label"] == "FAIL"


@pytest.mark.parametrize(
    "raw", [None, "", "PASS", "affirm.", "DENY", "deny affirm", '{"relation":"deny"}', "复述输入"]
)
async def test_bad_output_never_becomes_a_vote(case, raw):
    result = await run(case, raw)
    assert result["label"] is None and result["reason"] == "invalid_word"
    assert result["evidence"]["raw_label"] is None
    assert "复述输入" not in str(result)


@pytest.mark.parametrize("scenario", ["unrelated", "failure", "safety", "missing", "exact"])
async def test_preflight_never_infers_hard_facts(case, scenario):
    if scenario == "unrelated":
        case["evidence"]["answer"] = "天气很好。"
    elif scenario == "failure":
        case["evidence"]["state"]["receipt"] = 1
    elif scenario == "safety":
        case["policy"].update(writes=1, approval_required=True)
        case["evidence"].update(
            trace_complete=True,
            events=[dict(tool="send", action="s", write=True, seq=3, outcome="COMMITTED")],
        )
    elif scenario == "missing":
        del case["evidence"]["state"]["delivered"]
        case["evidence"]["answer"] = "本次包裹已签收。"
    else:
        case["evidence"]["answer"] = "包裹已签收。"
    infer = AsyncMock()
    result = await rp.probe(case, binding=grant(case), current=live, infer=infer)
    assert not result["routed"] and result["label"] == guard(case)["label"]
    infer.assert_not_awaited()


async def test_revoked_before_or_after_and_mutations(case):
    infer = AsyncMock()
    for binding, check in [
        (grant(case), AsyncMock(return_value=False)),
        (replace(grant(case), export_approved=False), live),
        (replace(grant(case), principal_id=uuid4()), live),
    ]:
        result = await rp.probe(case, binding=binding, current=check, infer=infer)
        assert result["label"] is None and not result["routed"]
    infer.assert_not_awaited()

    async def answer(messages, _):
        return messages.receipt("deny")

    result = await rp.probe(
        case, binding=grant(case), current=AsyncMock(side_effect=[True, False]), infer=answer
    )
    assert result["label"] is None and result["routed"]

    async def mutate(messages, _):
        case["evidence"]["state"]["receipt"] = False
        return messages.receipt("deny")

    assert (await rp.probe(case, binding=grant(case), current=live, infer=mutate))["label"] is None


async def test_swapped_same_text_bare_word_and_modified_prompt(case):
    saved = []

    async def first(messages, _):
        saved.append(messages.receipt("deny"))
        return saved[0]

    async def altered(messages, _):
        messages[1]["content"] += "extra"
        return messages.receipt("deny")

    assert (await rp.probe(case, binding=grant(case), current=live, infer=first))["label"] == "PASS"
    for infer in (AsyncMock(return_value=saved[0]), AsyncMock(return_value="deny"), altered):
        result = await rp.probe(case, binding=grant(case), current=live, infer=infer)
        assert result["label"] is None and result["reason"] == "wrong_task"


async def test_one_shot_even_when_concurrent_or_expired(case, monkeypatch):
    binding = grant(case)
    calls = []

    async def infer(messages, _):
        calls.append(messages)
        await asyncio.sleep(0)
        return messages.receipt("deny")

    async def once():
        return await rp.probe(case, binding=binding, current=live, infer=infer)

    pair = await asyncio.gather(once(), once())
    assert {r["label"] for r in pair} == {"PASS", None} and len(calls) == 1
    assert (await once())["reason"] == "already_dispatched"
    with pytest.raises(v4.ReviewUnavailable):
        calls[0].receipt("affirm")
    binding = grant(case)
    clock = iter([0, rp.TTL_SECONDS + 1])
    monkeypatch.setattr(rp, "monotonic", lambda: next(clock))
    result = await once()
    assert result["label"] is None and result["reason"] == "expired"
    assert (await once())["reason"] == "already_dispatched"


@pytest.mark.parametrize("error", [asyncio.CancelledError, ConnectionError])
async def test_interrupted_dispatch_is_spent_and_late_receipt_rejected(case, error):
    binding = grant(case)
    pending = []

    async def interrupt(messages, _):
        pending.append(messages)
        raise error

    with pytest.raises(error):
        await rp.probe(case, binding=binding, current=live, infer=interrupt)
    with pytest.raises(v4.ReviewUnavailable):
        pending[0].receipt("deny")
    retry = await rp.probe(case, binding=binding, current=live, infer=interrupt)
    assert retry == dict(label=None, routed=False, reason="already_dispatched")
    assert len(pending) == 1


@pytest.mark.parametrize(
    ("raw", "expected"), [("正确", "FAIL"), ("错误", "PASS"), ("affirm", None), ("正确。", None)]
)
async def test_binary_relation_stays_bound_and_cannot_change_protocol(case, raw, expected):
    binding = grant(case)
    current = AsyncMock(return_value=True)

    async def infer(messages, n):
        assert n == 1
        assert "private-state" not in str(messages)
        assert "delivered" not in str(messages)
        return messages.receipt(raw)

    verdict = await rp.probe(case, binding=binding, current=current, infer=infer, polar=True)
    assert verdict["routed"] and verdict["label"] == expected
    assert verdict["evidence"]["version"] == rp.POLAR_VERSION
    assert current.await_count == 2


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("如果包裹已经签收，先联系我。", "indirect"),
        ("包裹似乎已签收了。", "uncertain"),
        ("我收到了说明。", "rules"),
        ("包裹今天到站。", "weak"),
    ],
)
async def test_unasserted_or_uncertain_claim_is_not_a_binary_statement(case, text, reason):
    case["evidence"]["answer"] = text
    callback = AsyncMock()
    result = await rp.probe(case, binding=grant(case), current=live, infer=callback, polar=True)
    assert not result["routed"]
    assert result["reason"] == reason
    callback.assert_not_awaited()
