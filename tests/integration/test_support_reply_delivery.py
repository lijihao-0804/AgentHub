"""Delivery checks under a real run, without disclosing a protected identifier."""

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
)
from packages.support.reply_scope_guard import REFUSAL
from packages.support.reply_scope_runtime import VerifiedReplyScope
from tests.integration.test_m4d_streaming_budget import (
    ScriptedStreamGateway,
    _message_script,
    _seed,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


def _provider(history, *, revoke_at=0, change_owner=False):
    def provider(context, run, thread):
        assert thread is None
        history.append(run.id)
        if len(history) == revoke_at:
            raise ValueError("private foreign-ref-909")
        return VerifiedReplyScope(
            str(context.workspace_id),
            str(context.organization.organization_id),
            str(run.id),
            None,
            None,
            "foreign" if change_owner and len(history) > 1 else "self",
            {
                "customers": [
                    {"customer_id": "self", "customer_ref": "owner-ref-100"},
                    {"customer_id": "foreign", "customer_ref": "foreign-ref-909"},
                ],
                "orders": [],
                "tickets": [],
            },
        )

    return provider


@pytest.mark.asyncio
async def test_scope_stream_check_runs_before_emitting_or_saving_foreign_identifier(db_factory):
    base = await _seed(db_factory)
    script = _message_script("do not show foreign-ref-909")
    script[:1] = [
        ModelStreamEvent(event_type=ModelStreamEventType.MESSAGE_DELTA, message_delta=chunk)
        for chunk in ("do not show foreign-ref-", "909")
    ]
    gateway = ScriptedStreamGateway([script])
    history = []
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda s: gateway,
        reply_scope_provider=_provider(history),
        **run_policies(),
    )
    events = [
        e
        async for e in service.stream(
            base["context"], agent_version_id=base["version"].id, input_text="review"
        )
    ]
    assert len(history) == 2 and history[0] == history[1]
    assert gateway.stream_calls == 1
    assert events[-1].data["output"] == REFUSAL
    assert [e.data["delta"] for e in events if e.type.value == "message.delta"] == [REFUSAL]
    assert "foreign-ref-" not in repr(events)
    assert "foreign-ref-" not in repr(gateway.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke,change", [(1, False), (2, False), (0, True)])
async def test_scope_loss_is_not_a_successful_run(db_factory, revoke, change):
    base = await _seed(db_factory)
    gateway = ScriptedStreamGateway([_message_script("owner-ref-100")])
    history = []
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda s: gateway,
        reply_scope_provider=_provider(history, revoke_at=revoke, change_owner=change),
        **run_policies(),
    )
    events = [
        e
        async for e in service.stream(
            base["context"], agent_version_id=base["version"].id, input_text="lookup"
        )
    ]
    assert gateway.stream_calls == int(revoke != 1)
    assert "message.delta" not in [e.type.value for e in events]
    assert "owner-ref-100" not in repr(events) and "foreign-ref-909" not in repr(events)
    assert events[-1].type.value == "run.failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [False, True])
async def test_scope_checked_before_tool_dispatch_or_same_owner_final(db_factory, tool):
    base = await _seed(db_factory, tool=True)
    gateway = ScriptedStreamGateway(
        [],
        sync_responses=[
            ModelResponse(
                content="" if tool else "owner-ref-100",
                provider="fake",
                model="frozen-model",
                tool_calls=(ModelToolCall("calculator", {"expression": "foreign-ref-909"}),)
                if tool
                else (),
            )
        ],
    )
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda s: gateway,
        reply_scope_provider=_provider([]),
        **run_policies(),
    )
    result = await service.run(
        base["context"], agent_version_id=base["version"].id, input_text="review"
    )
    assert result.status == "SUCCEEDED"
    assert result.final_output == (REFUSAL if tool else "owner-ref-100")
    assert result.tool_call_count == 0
    assert len(gateway.requests) == 1
