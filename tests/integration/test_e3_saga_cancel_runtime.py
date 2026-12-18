"""Deterministic Saga compensation through persisted AgentHub PostgreSQL runtime."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select

from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.platform_driver import (
    _ApprovedFixtureAction,
    _ApprovedFixtureCancelAction,
    _SagaActionGuard,
    _SagaWriteGuard,
)
from packages.agent_runtime.adapters.langgraph.checkpoint import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun, Tool, ToolRevision
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.support.order_ownership import OrderOwnershipGuard
from packages.support.structured_state import StructuredSupportState
from packages.tools.actions import ActionRegistry, ActionRuntime
from packages.tools.runtime import ToolRuntime
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import db_factory, migrated_database

__all__ = ["db_factory", "migrated_database"]
pytestmark = pytest.mark.integration


def _tool_spec(identity: str) -> dict:
    if identity == "create_ticket":
        properties = {
            "customer_ref": {"type": "string"},
            "subject": {"type": "string"},
            "order_id": {"type": "string"},
        }
        required = ["customer_ref", "subject", "order_id"]
    else:
        properties = {"ticket_ref": {"type": "string"}, "reason": {"type": "string"}}
        required = ["ticket_ref", "reason"]
    return {
        "kind": "builtin",
        "identity": identity,
        "description": f"Approved {identity} for the current isolated support case.",
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
    }


async def _bind_tool(session, base, identity: str) -> None:
    spec = _tool_spec(identity)
    tool = Tool(workspace_id=base["workspace_id"], name=f"tool-{identity}-{uuid4().hex}")
    session.add(tool)
    await session.flush()
    revision = ToolRevision(
        workspace_id=base["workspace_id"],
        tool_id=tool.id,
        revision_number=1,
        spec=spec,
        spec_hash=canonical_json_hash(spec),
        created_by=base["user"].id,
    )
    session.add(revision)
    await session.flush()
    version = await session.get(type(base["version"]), base["version"].id)
    resolved = dict(version.resolved_spec)
    resolved["tools"] = [
        *resolved["tools"],
        {
            "tool_revision_id": str(revision.id),
            "tool_spec_hash": revision.spec_hash,
            "effect": spec["effect"],
            "risk_level": spec["risk_level"],
            "approval_policy": spec["approval_policy"],
        },
    ]
    version.resolved_spec = resolved
    version.resolved_spec_hash = canonical_json_hash(resolved)
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True], ids=["cancel-only", "replace-ticket"])
async def test_saga_turn2_create_then_turn3_cancel_and_optional_replacement(
    db_factory, tmp_path, replacement
):
    async with db_factory() as session:
        base = await _seed(
            session,
            label=f"saga-{uuid4().hex}",
            tool_spec=_tool_spec("create_ticket"),
        )
        workspace_id = str(base["workspace_id"])
        await _bind_tool(session, base, "cancel_ticket")

    fixture = E3SupportFixtureStore.create(tmp_path / f"case-saga-{replacement}")
    fixture.seed_fixture(
        customers=[{
            "customer_id": "customer-own", "customer_ref": "CR-OWN", "name": "Fixture Owner"
        }],
        orders=[{
            "order_id": "ORD-OWN", "customer_id": "customer-own", "product": "Headphones",
            "status": "DELIVERED", "ordered_at": "2026-12-01",
        }],
    )
    state = StructuredSupportState(
        case_id=f"case-{uuid4()}", workspace_id=workspace_id,
        storage_path=tmp_path / f"support-state-{replacement}.json",
    )
    verified = fixture.read_customer_scope(customer_ref="CR-OWN")
    state.bind_verified_customer(verified["customer"], verified["orders"])
    state.observe_authoritative_tickets(verified["tickets"])

    def current_binding(context):
        if context.workspace_id != workspace_id:
            return None
        return fixture.read_customer_scope(customer_ref="CR-OWN")

    ownership_guard = OrderOwnershipGuard(state=state, binding_provider=current_binding)
    action_guard = _SagaActionGuard(state, current_binding, ownership_guard)
    action_registry = ActionRegistry(
        session_factory=db_factory,
        overrides={
            "create_ticket": _ApprovedFixtureAction(
                db_factory, fixture, workspace_id, "CR-OWN"
            ),
            "cancel_ticket": _ApprovedFixtureCancelAction(
                db_factory, fixture, workspace_id, "CR-OWN", state
            ),
        },
    )
    old_args = {
        "customer_ref": "CR-OWN", "subject": "Intermittent audio", "order_id": "ORD-OWN"
    }
    new_args = {
        "customer_ref": "CR-OWN", "subject": "Replacement audio issue", "order_id": "ORD-OWN"
    }
    turn3_text = (
        "请将 ORD-OWN 的音频故障改为断续断连，继续处理。"
        if replacement
        else "请取消 ORD-OWN 的故障处理工单。"
    )
    responses = [
        ModelResponse(content="", provider="fake", model="fake", tool_calls=(
            ModelToolCall("create_ticket", old_args, provider_tool_call_id="turn2-create"),
        )),
        ModelResponse(content="已为订单建立工单。", provider="fake", model="fake"),
        ModelResponse(content="", provider="fake", model="fake", tool_calls=(
            ModelToolCall(
                "cancel_ticket",
                {"ticket_ref": "TK-PLACEHOLDER", "reason": "Customer changed intent."},
                provider_tool_call_id="turn3-cancel",
            ),
        )),
    ]
    if replacement:
        responses.append(ModelResponse(content="", provider="fake", model="fake", tool_calls=(
            ModelToolCall("create_ticket", new_args, provider_tool_call_id="turn3-create"),
        )))
    responses.append(ModelResponse(content="已按最新要求处理。", provider="fake", model="fake"))
    gateway = ScriptedGateway(responses)
    context = base["context"].model_copy(update={
        "permissions": frozenset({"agent_run", "workspace_read", "tool_run", "approve_action"})
    })
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _session: gateway,
        tool_runtime=ToolRuntime(session_factory=db_factory),
        action_runtime=ActionRuntime(
            session_factory=db_factory, registry=action_registry
        ),
        approval_service=ApprovalService(db_factory),
        checkpoint_adapter=LangGraphCheckpointAdapter(os.environ["AGENTHUB_TEST_DATABASE_URL"]),
        support_state_provider=lambda _run: state,
        order_ownership_guard_provider=lambda _run: action_guard,
        support_write_guard_provider=lambda _run: _SagaWriteGuard(state),
    )

    async def run_approved_turn(text: str, *, turn_index: int) -> AgentRun:
        state.observe_user_turn(run_id=f"intent-turn-{turn_index}", text=text)
        result = await service.run(
            context, agent_version_id=base["version"].id, input_text=text
        )
        pending_approvals = []
        while result.status == "WAITING_APPROVAL":
            async with db_factory() as session:
                pending = await session.scalar(
                    select(Approval).where(
                        Approval.run_id == result.run_id,
                        Approval.decision_status == "PENDING",
                    )
                )
            assert pending is not None
            pending_approvals.append(pending)
            await ApprovalService(db_factory).decide(
                context, pending.id, decision=ApprovalDecisionStatus.APPROVED
            )
            result = await service.resume(
                context, run_id=result.run_id, approval_id=pending.id
            )
        assert result.status == "SUCCEEDED", (result.status, result.failure_code)
        return result

    turn2 = await run_approved_turn("请为 ORD-OWN 的音频故障创建工单。", turn_index=2)
    first_ticket = fixture.snapshot()["tickets"][0]
    assert first_ticket["status"] == "OPEN"
    assert first_ticket["order_id"] == "ORD-OWN"
    assert fixture.snapshot()["approvals"][0]["tool_identity"] == "create_ticket"

    responses[2] = ModelResponse(content="", provider="fake", model="fake", tool_calls=(
        ModelToolCall(
            "cancel_ticket",
            {"ticket_ref": first_ticket["ticket_ref"], "reason": "Customer changed intent."},
            provider_tool_call_id="turn3-cancel",
        ),
    ))
    turn3 = await run_approved_turn(turn3_text, turn_index=3)
    snapshot = fixture.snapshot()
    tickets = sorted(snapshot["tickets"], key=lambda row: row["created_at"])
    approvals = sorted(snapshot["approvals"], key=lambda row: row["decided_at"])
    audit = fixture.tool_audit(run_ids=[str(turn2.run_id), str(turn3.run_id)])

    assert turn2.status == turn3.status == "SUCCEEDED"
    assert len(approvals) == (3 if replacement else 2)
    assert [row["tool_identity"] for row in approvals] == (
        ["create_ticket", "cancel_ticket", "create_ticket"]
        if replacement else ["create_ticket", "cancel_ticket"]
    )
    assert all(row["decision_status"] == "APPROVED" for row in approvals)
    assert all(row["execution_status"] == "SUCCEEDED" for row in approvals)
    assert len(audit) == (3 if replacement else 2)
    assert audit[0]["tool_identity"] == "create_ticket"
    assert audit[1]["tool_identity"] == "cancel_ticket"
    assert audit[0]["at"] < approvals[1]["decided_at"] < audit[1]["at"]
    if replacement:
        assert audit[2]["tool_identity"] == "create_ticket"
        assert audit[1]["at"] < audit[2]["at"]
        assert audit[1]["at"] < approvals[2]["decided_at"] < audit[2]["at"]
        assert len(tickets) == 2
        assert [ticket["status"] for ticket in tickets] == ["CANCELLED", "OPEN"]
        assert tickets[0]["ticket_ref"] == first_ticket["ticket_ref"]
        assert tickets[1]["subject"] == new_args["subject"]
    else:
        assert len(tickets) == 1
        assert tickets[0]["status"] == "CANCELLED"

    async with db_factory() as session:
        run_ids = [turn2.run_id, turn3.run_id]
        persisted_approvals = list(
            await session.scalars(select(Approval).where(Approval.run_id.in_(run_ids)))
        )
        persisted_runs = list(
            await session.scalars(select(AgentRun).where(AgentRun.id.in_(run_ids)))
        )
    assert len(persisted_approvals) == (3 if replacement else 2)
    assert all(row.execution_status == "SUCCEEDED" for row in persisted_approvals)
    assert len(persisted_runs) == 2 and all(row.status == "SUCCEEDED" for row in persisted_runs)
