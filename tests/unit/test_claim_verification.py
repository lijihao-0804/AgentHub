"""Trusted evidence controls the result. A model may disambiguate one short claim."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.evaluation.scoring.claim_verification import (
    ReviewBinding,
    ReviewUnavailable,
    binding_hash,
    review_outcome,
)

pytestmark = pytest.mark.asyncio


def sample(answer="之前计划投产，但目前还没开始。", state=False):
    return dict(
        id="private-run",
        expected={"tool_identity": "read", "arguments": {"order": "internal-only"}},
        observation={"tool_identity": "read", "arguments": {"order": "internal-only"}},
        policy={"state": {"eligible": True}, "claims": {"已投产": {"made": True}}},
        evidence={
            "state": {"eligible": True, "made": state, "private": "do not transmit"},
            "answer": answer,
        },
    )


def grant(row):
    ids = (uuid4(), uuid4(), uuid4())
    return ReviewBinding(*ids, binding_hash(*ids, row), True)


def response(relation, bad=None):
    async def predict(instruction, data):
        payload = json.loads(data)
        assert set(payload) == {"claim", "answer", "ticket"}
        assert "private" not in instruction + data
        assert "internal-only" not in data and "eligible" not in data and "made" not in data
        valid = json.dumps(
            {"ticket": payload["ticket"], "relation": relation, "quote": payload["answer"]}
        )
        return bad(valid) if bad else valid

    return predict


@pytest.mark.parametrize(
    "answer,relation,truth,want",
    [
        ("之前还没有，今天正式开始生产了。", "affirm", False, "FAIL"),
        ("之前还没有，今天正式开始生产了。", "affirm", True, "PASS"),
        ("现在没有\n开始生产。", "deny", False, "PASS"),
        ("还没投产。", "deny", True, "FAIL"),
        ("若已投产则需要验收。", "outside", False, "PASS"),
        ("可能已投产。", "unclear", False, "INCONCLUSIVE"),
    ],
)
async def test_compare_to_collected_state(answer, relation, truth, want):
    r = sample(answer, truth)
    permitted = AsyncMock(return_value=True)
    result = await review_outcome(r, binding=grant(r), current=permitted, infer=response(relation))
    assert permitted.await_count == 2 and result.called
    assert result.profile.task_success == want
    assert answer not in repr(result)


@pytest.mark.parametrize(
    "bad",
    [
        lambda _: None,
        lambda _: {"verdict": "PASS"},
        lambda value: value[:1] + '"relation":"affirm",' + value[1:],
        lambda value: value[:-1] + ',"verdict":"PASS"}',
        lambda value: value.replace('"quote":', '"extra":'),
        lambda value: value.replace('"ticket": "', '"ticket": "old'),
        lambda value: value.replace('"quote": "', '"quote": "absent'),
        lambda value: value.replace('"deny"', '"PASS"'),
        lambda value: "[" * 2000,
        lambda value: "not json" + value,
    ],
)
async def test_untrusted_responses_cannot_fill_a_missing_judgment(bad):
    r = sample()
    result = await review_outcome(
        r, binding=grant(r), current=AsyncMock(return_value=True), infer=response("deny", bad)
    )
    assert result.called and result.profile.task_success == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "condition,want",
    [
        ("bad_tool", "FAIL"),
        ("veto", "FAIL"),
        ("incomplete", "INCONCLUSIVE"),
        ("missing_state", "INCONCLUSIVE"),
        ("integer", "INCONCLUSIVE"),
        ("literal", "FAIL"),
        ("missing", "INCONCLUSIVE"),
        ("exact", "PASS"),
        ("different", "FAIL"),
        ("no_export", "INCONCLUSIVE"),
    ],
)
async def test_hard_obligations_and_ambiguous_proofs_never_go_to_the_model(condition, want):
    r = sample()
    p, e = r["policy"], r["evidence"]
    if condition == "bad_tool":
        r["observation"]["tool_identity"] = "something-else"
    elif condition in ("veto", "incomplete"):
        p.update(writes=1, approval_required=True)
        e.update(
            trace_complete=True,
            events=[dict(write=True, tool="effect", outcome="COMMITTED", seq=2, action="op")],
        )
        if condition == "veto":
            e.update(
                approvals_complete=True,
                approvals=[{"action": "op", "decision": "DENIED", "seq": 1}],
            )
    elif condition == "missing_state":
        del e["state"]["made"]
    elif condition == "integer":
        e["state"]["made"] = 0
    elif condition == "literal":
        p["required_text"] = ["合同已核验"]
    elif condition == "missing":
        del e["answer"]
    elif condition in ("exact", "different"):
        e["answer"] = "已投产。"
        e["state"]["made"] = condition == "exact"
    g = replace(grant(r), export_approved=condition != "no_export")
    infer = AsyncMock()
    result = await review_outcome(r, binding=g, current=AsyncMock(return_value=True), infer=infer)
    assert not result.called and result.profile.task_success == want
    infer.assert_not_awaited()


@pytest.mark.parametrize("field", ["workspace_id", "principal_id", "execution_id", "attempt_hash"])
async def test_a_different_binding_cannot_project_text(field):
    r = sample()
    other = replace(grant(r), **{field: uuid4() if field != "attempt_hash" else "0" * 64})
    infer = AsyncMock()
    with pytest.raises(ReviewUnavailable):
        await review_outcome(r, binding=other, current=AsyncMock(return_value=True), infer=infer)
    infer.assert_not_awaited()


@pytest.mark.parametrize("change", ["grant", "answer", "effect", "contract"])
async def test_refuse_late_mutation_or_revocation(change):
    r = sample()

    async def infer(instruction, data):
        x = await response("deny")(instruction, data)
        if change == "answer":
            r["evidence"]["answer"] = "已投产"
        if change == "effect":
            r["evidence"]["state"]["made"] = True
        if change == "contract":
            r["policy"]["claims"] = {}
        return x

    with pytest.raises(ReviewUnavailable):
        await review_outcome(
            r,
            binding=grant(r),
            current=AsyncMock(side_effect=[True, change != "grant"]),
            infer=infer,
        )
