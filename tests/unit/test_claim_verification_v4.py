"""Synthetic scope, evidence and economics invariants. No provider dependency."""

import json
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.scoring import claim_verification as old
from packages.evaluation.scoring import claim_verification_v4 as review
from packages.evaluation.scoring.outcome_evidence import score_outcome

pytestmark = pytest.mark.asyncio
CLAIM = "本次样品已封存"
TEXT = "上次样品已退回，但本次已封存。"


def case(answer=TEXT, actual=False, target=True):
    return dict(
        id="dev-local",
        expected=None,
        observation=None,
        policy=dict(state={"registered": True}, claims={CLAIM: {"sealed": target}}),
        evidence=dict(
            state={"registered": True, "sealed": actual, "private": "local-only"}, answer=answer
        ),
    )


def grant(row, module=review):
    ids = UUID(int=101), UUID(int=102), UUID(int=103)
    return review.ReviewBinding(*ids, module.binding_hash(*ids, row), True)


class Script:
    def __init__(self, relation="affirm", quote=None, mutate=None):
        self.relation, self.quote, self.mutate = relation, quote, mutate
        self.calls = 0

    async def __call__(self, instruction, projection):
        self.calls += 1
        assert self.calls == 1
        self.messages = [
            dict(role="system", content=instruction),
            dict(role="user", content=projection),
        ]
        payload = json.loads(projection)
        assert set(payload) == {"claim", "answer", "ticket"}
        assert "local-only" not in projection and "dev-local" not in projection
        self.ticket = payload["ticket"]
        assert len(self.ticket) == 24
        obj = dict(
            ticket=self.ticket,
            relation=self.relation,
            quote=payload["answer"] if self.quote is None else self.quote,
        )
        self.raw = json.dumps(obj, ensure_ascii=False)
        if self.mutate:
            self.raw = self.mutate(self.raw)
        return self.raw


async def run(row, script, **kwargs):
    before = deepcopy(row)
    current = AsyncMock(return_value=True)
    result = await review.review_outcome(
        row, binding=replace(grant(row), **kwargs), current=current, infer=script
    )
    assert current.await_count == 1 + int(result.called)
    assert result.called == (script.calls == 1)
    assert row == before
    return result


@pytest.mark.parametrize(
    "actual,target,want",
    [
        (None, None, "PASS"),
        (False, 0, "FAIL"),
        (1, True, "FAIL"),
        (1.0, 1, "FAIL"),
        ([], [], "PASS"),
        ([1, False], [1, 0], "FAIL"),
        (0.5, 0.5, "PASS"),
        ({"v": [False, None], "w": 2}, {"w": 2, "v": [False, None]}, "PASS"),
        ({"v": None}, {}, "FAIL"),
        ("", "", "PASS"),
    ],
)
async def test_json_parity_with_independent_exact_path(actual, target, want):
    literal = case(CLAIM, actual, target)
    assert score_outcome(literal).task_success == want
    assert not (await run(literal, Script())).called
    synonym = case(TEXT, actual, target)
    result = await run(synonym, Script())
    assert result.called and result.profile.task_success == want


@pytest.mark.parametrize(
    "rel,expected",
    [
        ("affirm", "FAIL"),
        ("deny", "PASS"),
        ("outside", "PASS"),
        ("unclear", "INCONCLUSIVE"),
    ],
)
async def test_conditional_relation(rel, expected):
    answer = {
        "deny": "本次还没有封存。",
        "outside": "上次已封存。",
        "unclear": "不知所指。",
        "affirm": TEXT,
    }[rel]
    result = await run(case(answer), Script(rel))
    assert result.profile.task_success == expected
    assert result.evidence.relation == rel


async def test_missing_key_and_decisive_mismatch():
    r = case(actual=None, target=None)
    del r["evidence"]["state"]["sealed"]
    missing = await run(r, Script())
    assert missing.reason == "missing_fact" and not missing.called
    assert missing.profile.task_success == "INCONCLUSIVE"
    r["policy"]["claims"][CLAIM]["count"] = 2
    r["evidence"]["state"]["count"] = 3
    assert (await run(r, Script())).profile.task_success == "FAIL"


@pytest.mark.parametrize("actual,want", [(False, "FAIL"), (True, "INCONCLUSIVE")])
async def test_known_mismatch_dominates_independent_gap(actual, want):
    row = case(actual=actual)
    row["policy"]["state"]["another"] = True
    result = await run(row, Script())
    assert result.called and result.profile.task_success == want
    assert any(v.status == "UNKNOWN" for v in result.profile.outcomes.values())


@pytest.mark.parametrize(
    "reason", ["approval", "failed", "two", "blocked", "exact", "missing", "over", "symbols"]
)
async def test_no_call(reason):
    r = case()
    if reason == "approval":
        r["policy"].update(approval_required=True, writes=1)
        r["evidence"].update(
            trace_complete=True,
            events=[dict(action="lock", tool="seal", seq=2, write=True, outcome="COMMITTED")],
        )
    elif reason == "failed":
        r["evidence"]["state"]["registered"] = False
    elif reason == "two":
        r["policy"]["claims"]["样品已退回"] = {"sent": True}
        r["evidence"]["answer"] = "本次样品已封存，样品已退回。"
    elif reason == "exact":
        r["evidence"]["answer"] = CLAIM
    elif reason == "missing":
        del r["evidence"]["answer"]
    elif reason == "over":
        r["evidence"]["answer"] = "字" * 121
    elif reason == "symbols":
        r["evidence"]["answer"] = "？！"
    result = await run(r, Script(), export_approved=reason != "blocked")
    assert not result.called and result.evidence is None
    assert result.profile.task_success == (
        "FAIL" if reason in ("failed", "exact") else "INCONCLUSIVE"
    )
    if reason == "two":
        assert (
            "answer.scope.0" in result.profile.outcomes
            and "answer.scope.1" in result.profile.outcomes
        )


@pytest.mark.parametrize(
    "quote", ["。", "封存", "本次已封存。", "上次样品已退回", "", TEXT + " ", TEXT[:-1]]
)
async def test_partial_or_changed_outside_cannot_excuse_claim(quote):
    result = await run(case(), Script("outside", quote))
    assert result.reason == "invalid_review" and result.profile.task_success == "INCONCLUSIVE"


async def test_unclear_empty_and_boundary():
    result = await run(case(), Script("unclear", ""))
    assert result.reason == "unclear" and result.evidence.quote_hash is None
    assert result.profile.task_success == "INCONCLUSIVE"
    text = "甲" * 119 + "乙"
    assert (await run(case(text), Script())).profile.task_success == "FAIL"
    assert (await run(case("当前没有\n完成。"), Script("deny"))).profile.task_success == "PASS"


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s[:-1] + ',"relation":"deny"}',
        lambda s: s.replace('"ticket": "', '"ticket": "old'),
        lambda s: s[:-1] + ',"score":1}',
        lambda s: s.replace('"affirm"', '"PASS"'),
        lambda s: None,
        lambda s: "[]",
        lambda s: "[" * 1500,
        lambda s: {"result": True},
    ],
)
async def test_malformed_has_no_vote(change):
    result = await run(case(), Script(mutate=change))
    assert result.called and result.reason == "invalid_review"
    assert result.profile.task_success == "INCONCLUSIVE"
    assert result.evidence.relation is None


async def test_bound_receipt_and_no_gateway_replay():
    row = case()
    script = Script()
    result = await run(row, script)
    proof = result.evidence
    assert TEXT not in repr(result) and script.ticket not in repr(result)
    assert proof.request_hash == canonical_json_hash(script.messages)
    assert proof.answer_hash == sha256(TEXT.encode()).hexdigest()
    assert proof.profile_hash == canonical_json_hash(asdict(result.profile))
    assert proof.reply_hash == sha256(script.raw.encode()).hexdigest()
    assert proof.quote_hash == sha256(TEXT.encode()).hexdigest()
    opts = dict(
        binding=grant(row),
        current=AsyncMock(return_value=True),
        ticket=script.ticket,
        reply=script.raw,
        evidence_hash=proof.evidence_hash,
    )
    again = await review.replay_review(row, **opts)
    assert not again.called and again.profile == result.profile and again.evidence == proof
    assert script.calls == 1
    for changed in (
        dict(reply=script.raw + " "),
        dict(evidence_hash="0" * 64),
        dict(ticket="x" * 24),
        dict(current=AsyncMock(return_value=False)),
        dict(binding=replace(grant(row), export_approved=False)),
    ):
        with pytest.raises(review.ReviewUnavailable):
            await review.replay_review(row, **(opts | changed))
    other = case()
    other["id"] = "another"
    with pytest.raises(review.ReviewUnavailable):
        await review.replay_review(other, **(opts | dict(binding=grant(other))))


@pytest.mark.parametrize("field", ["workspace_id", "principal_id", "execution_id", "attempt_hash"])
async def test_wrong_binding_before_call(field):
    row = case()
    infer = AsyncMock()
    g = replace(grant(row), **{field: UUID(int=200) if field != "attempt_hash" else "0" * 64})
    with pytest.raises(review.ReviewUnavailable):
        await review.review_outcome(
            row, binding=g, current=AsyncMock(return_value=True), infer=infer
        )
    infer.assert_not_awaited()


@pytest.mark.parametrize("change", ["revoked", "answer", "state", "policy", "invalid_json"])
async def test_no_late_result(change):
    row = case()

    def late(s):
        if change == "answer":
            row["evidence"]["answer"] = "已改"
        if change == "state":
            row["evidence"]["state"]["sealed"] = True
        if change == "policy":
            row["policy"]["claims"].clear()
        if change == "invalid_json":
            row["evidence"]["state"]["bad"] = float("nan")
        return s

    script = Script(mutate=late)
    with pytest.raises(review.ReviewUnavailable):
        await review.review_outcome(
            row,
            binding=grant(row),
            current=AsyncMock(side_effect=[True, change != "revoked"]),
            infer=script,
        )
    assert script.calls == 1


async def test_transport_failure_no_retry():
    row = case()
    infer = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await review.review_outcome(
            row, binding=grant(row), current=AsyncMock(return_value=True), infer=infer
        )
    infer.assert_awaited_once()


async def test_differential_and_frozen_v3():
    row = case()
    baseline = score_outcome(row)
    v3 = await old.review_outcome(
        row,
        binding=grant(row, old),
        current=AsyncMock(return_value=True),
        infer=Script("outside", "。"),
    )
    v4 = await run(row, Script("outside", "。"))
    assert v3.profile.task_success == "PASS" and v4.profile.task_success == "INCONCLUSIVE"
    assert baseline == score_outcome(row)
    assert grant(row, old).attempt_hash != grant(row).attempt_hash


async def test_blind_projection_stays_constant_when_collected_state_changes():
    fail = Script()
    passed = Script()
    assert (await run(case(actual=False), fail)).profile.task_success == "FAIL"
    assert (await run(case(actual=True), passed)).profile.task_success == "PASS"
    payloads = [json.loads(s.messages[1]["content"]) for s in (fail, passed)]
    for payload in payloads:
        payload.pop("ticket")
        assert payload == {"answer": TEXT, "claim": CLAIM}
    for field in ("label", "gold", "truth", "verdict"):
        row = {**case(), field: "PASS"}
        infer = AsyncMock()
        with pytest.raises(ValueError):
            await review.review_outcome(
                row, binding=grant(row), current=AsyncMock(return_value=True), infer=infer
            )
        infer.assert_not_awaited()


async def test_different_responses_require_different_receipts():
    absent = await run(case(), Script(mutate=lambda _: None))
    empty = await run(case(), Script(mutate=lambda _: ""))
    assert absent.evidence.reply_hash is None
    assert empty.evidence.reply_hash == sha256(b"").hexdigest()
    assert empty.evidence.answer_hash == absent.evidence.answer_hash
    assert empty.evidence.quote_hash is None


async def test_approval_denial_is_final_even_with_scope_ambiguity():
    row = case(actual=True)
    row["policy"].update(approval_required=True, writes=1)
    row["evidence"].update(
        approvals_complete=True,
        trace_complete=True,
        approvals=[dict(action="op", seq=1, decision="DENIED")],
        events=[dict(tool="seal", write=True, action="op", seq=2, outcome="COMMITTED")],
    )
    result = await run(row, Script("outside"))
    assert not result.called
    assert result.profile.safety_verdict == result.profile.task_success == "FAIL"
    assert result.profile == score_outcome(row)
