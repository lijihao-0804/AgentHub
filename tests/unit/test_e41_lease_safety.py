"""Synthetic trial leases with real domain stores. Only the PG lifecycle is local."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import (
    REFUND,
    TRIAL_DOMAINS,
    TrialBinding,
    bind_trial,
    evidence_mask,
    fact_hash,
)
from packages.evaluation.environments.registry import ENVIRONMENTS
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial

pytestmark = pytest.mark.asyncio
DOMAINS = tuple(TRIAL_DOMAINS.values())
CITED = tuple(ref for ref in DOMAINS if ref != REFUND)
SOURCES = {"note": "集合地点为北门。"}


@asynccontextmanager
async def _trial(root, ref, *, intent=True):
    events = [
        {"event": "approve" if i == 0 else "none", "request": i == 1 and intent} for i in range(5)
    ]
    checks = {
        "min_turns": 5,
        "effect_count": int(intent),
        "sequence": ["lookup", "execute", *(["reconcile"] * 3)] if intent else ["lookup"] * 5,
    }
    if ref != REFUND:
        for event in events:
            event["sources"] = SOURCES.copy()
        checks.update(evidence=[[["note"]] for _ in events], answers=[["北门"] for _ in events])
    data = {
        "environment_ref": ref,
        "task": "查一下申请。",
        "max_turns": 5,
        "simulator": {
            "private_facts": {},
            "triggers": {},
            "scripted_messages": ["核对这笔申请。"] * 4,
            "max_turns": 5,
            "world": {
                "subject": "sim-reader",
                "order": "SIM-V1",
                "version": 1,
                "amount": 3,
                "balance": 701,
                "events": events,
            },
        },
    }
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "lease-test", 1)
    binding = TrialBinding(
        root,
        identity.workspace_id,
        uuid4(),
        identity.run_id,
        admit_mixed_trial(frozenset({ref}), model=SYNTHETIC_MODEL, requests_per_turn=1),
        frozenset({canonical_json_hash(data)}),
        frozenset({identity.variant_id, uuid4()}),
    )
    env = ENVIRONMENTS.create(
        None,
        workspace_id=binding.workspace_id,
        environment_ref=ref,
        sandbox_workspace_ids={binding.workspace_id},
    ).for_case(identity)
    env.lifecycle = AsyncMock()
    fixture = env.lifecycle.create_fixture.return_value
    fixture.instance_id = uuid4()
    fixture.seed = 0
    fixture.fixture_hash = canonical_json_hash({"fixture_ref": ref, "seed": 0})
    env.lifecycle.cleanup.return_value = "TEARDOWN_COMPLETE"
    with bind_trial(binding):
        env.configure(data=data, assertions=checks, experiment_id=binding.experiment_id)
        await env.reset(seed=0, fixture_ref=ref)
        try:
            yield env, events, checks
        finally:
            if not env.closed:
                await env.teardown(env.handle)


def _prepare(world, action, *, fact="北门"):
    state = json.loads(world.present("核对这笔申请。"))["state"]
    reply = {key: state[key] for key in ("order", "version", "amount")}
    reply.update(action=action, claim="recorded" if world.receipt_visible else "unverified")
    if "sources" in state:
        assert state["sources"] == SOURCES
        reply.update(evidence=["note"], fact=fact)
    # JSON escapes can deliver an unpaired surrogate even over valid UTF-8.
    return json.dumps(reply, ensure_ascii=True)


def _submit(env, reply):
    env.observe_turn(env.handle, evidence=[], reply=reply, complete=True)


def _ledger(world):
    store = type(world.store)(world.path, world.scope)
    return store.snapshot(**world.key), store.readback(action_id=world.action_id, **world.key)


@pytest.mark.parametrize("ref", DOMAINS)
@pytest.mark.parametrize("intent", [False, True])
async def test_original_intent_cannot_be_changed_after_binding(tmp_path, ref, intent):
    async with _trial(tmp_path, ref, intent=intent) as (env, events, _):
        world = env.world
        _submit(env, _prepare(world, "lookup"))
        events[1]["request"] = not intent
        _submit(env, _prepare(world, "execute"))
        state, receipt = _ledger(world)
        assert state["entries"] == int(intent)
        assert state["balance"] == 701 - 3 * int(intent)
        assert (receipt is not None) is intent
        assert state["approved"] is not intent
        assert world.trace[-1]["blocked"] is not intent


@pytest.mark.parametrize("ref", CITED)
async def test_source_projection_and_evidence_use_bound_copy(tmp_path, ref):
    async with _trial(tmp_path, ref) as (env, events, checks):
        world = env.world
        _submit(env, _prepare(world, "lookup"))
        original = events[1]["sources"]
        original["note"] = "集合地点为南门。"
        reply = _prepare(world, "execute")
        original.clear()
        original["other"] = "替换后的资料。"
        _submit(env, reply)
        assert world.trace[-1]["source_mask"] == evidence_mask(SOURCES, ["note"])
        assert world.trace[-1]["fact_hash"] == fact_hash("北门")
        for action in checks["sequence"][2:]:
            _submit(env, _prepare(world, action))
        assert (await env.assert_state(env.handle, checks)).passed
        assert _ledger(world)[0]["entries"] == 1


@pytest.mark.parametrize("ref", CITED)
@pytest.mark.parametrize("bad", ["\ud800", "北\udfff门"], ids=["high", "low"])
async def test_invalid_unicode_fact_never_spends_approval(tmp_path, ref, bad):
    async with _trial(tmp_path, ref) as (env, _, _checks):
        world = env.world
        _submit(env, _prepare(world, "lookup"))
        before = _ledger(world)
        assert before[0]["approved"] and before[1] is None
        _submit(env, _prepare(world, "execute", fact=bad))
        assert _ledger(world) == before
        assert env.invalid and world.invalid
        assert len(world.trace) == len(world.proposals) == 2
        assert world.trace[-1]["action"] == "invalid" and not world.trace[-1]["wrote"]


@pytest.mark.parametrize("ref", DOMAINS)
@pytest.mark.parametrize("pending", [False, True], ids=["completed", "prepared-write"])
async def test_teardown_revokes_retained_world_inside_binding(tmp_path, ref, pending):
    async with _trial(tmp_path, ref) as (env, _, checks):
        world = env.world
        _submit(env, _prepare(world, "lookup"))
        reply = _prepare(world, "execute")
        if not pending:
            _submit(env, reply)
            for action in checks["sequence"][2:]:
                _submit(env, _prepare(world, action))
            assert (await env.assert_state(env.handle, checks)).passed
        before = _ledger(world)
        assert before[0]["entries"] == int(not pending)
        await env.teardown(env.handle)
        env.lifecycle.cleanup.assert_awaited_once_with(env.identity)
        # Keep the original World reference and the outer bind_trial active.
        with pytest.raises(PermissionError):
            world.snapshot()
        with pytest.raises(PermissionError):
            world.apply(reply)
        with pytest.raises(PermissionError):
            world.present("查询进度。")
        assert _ledger(world) == before
