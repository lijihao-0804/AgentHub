from datetime import UTC, datetime
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph import checkpoint_config
from packages.approvals.completed_checkpoint import completed_action_matches
from packages.approvals.contracts import compute_logical_action_id
from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.contracts import ToolApprovalPolicy, ToolDefinition, ToolEffect, ToolRisk


def _evidence():
    run = NS(
        id=uuid4(),
        workspace_id=uuid4(),
        created_by=uuid4(),
        waiting_approval_id=uuid4(),
        agent_version_id=uuid4(),
    )
    tool = ToolDefinition(
        "create_ticket",
        uuid4(),
        "spec",
        "Create",
        {"type": "object"},
        ToolEffect.WRITE,
        ToolRisk.HIGH,
        ToolApprovalPolicy.ALWAYS,
        5,
    )
    args = {"subject": "review"}
    digest = canonical_json_hash(args)
    key = compute_logical_action_id(
        workspace_id=run.workspace_id,
        run_id=run.id,
        tool_revision_id=tool.revision_id,
        canonical_args_hash=digest,
        proposal_ordinal=1000,
    )
    stamp = datetime.now(UTC)
    approval = NS(
        id=run.waiting_approval_id,
        workspace_id=run.workspace_id,
        run_id=run.id,
        requested_by=run.created_by,
        agent_version_id=run.agent_version_id,
        canonical_arguments=args.copy(),
        canonical_args_hash=digest,
        tool_identity=tool.identity,
        tool_revision_id=tool.revision_id,
        proposal_round=1,
        logical_action_id=key,
        idempotency_key=key,
        safe_result={"ok": True},
        decision_status="APPROVED",
        execution_status="SUCCEEDED",
        execution_attempt_count=1,
        claimed_at=stamp,
        dispatch_started_at=stamp,
        executed_at=stamp,
        failure_code=None,
    )
    call = {"name": tool.identity, "arguments": args, "proposal_ordinal": 0}
    branch = "branch:to:action_execute"
    channels = {
        "run_id": str(run.id),
        "agent_version_id": str(run.agent_version_id),
        "model_round_count": 1,
        "tool_definitions": {tool.identity: tool},
        "proposed_tool_calls": [call],
        "action_calls": [{"call": call, "approval_id": str(approval.id)}],
        branch: None,
    }
    checkpoint = NS(
        config=checkpoint_config(run.workspace_id, run.id, checkpoint_id="stored"),
        pending_writes=[],
        checkpoint={
            "id": "stored",
            "channel_values": channels,
            "channel_versions": {branch: "v1"},
            "versions_seen": {},
        },
    )
    return run, approval, checkpoint


@pytest.mark.parametrize(
    "alter",
    [
        lambda r, a, c: setattr(a, "safe_result", None),
        lambda r, a, c: setattr(a, "logical_action_id", "other"),
        lambda r, a, c: setattr(a, "requested_by", uuid4()),
        lambda r, a, c: setattr(a, "execution_status", "UNKNOWN_OUTCOME"),
        lambda r, a, c: setattr(a, "tool_revision_id", uuid4()),
        lambda r, a, c: setattr(a, "dispatch_started_at", None),
        lambda r, a, c: setattr(r, "workspace_id", uuid4()),
        lambda r, a, c: setattr(r, "agent_version_id", uuid4()),
        lambda r, a, c: setattr(c, "pending_writes", None),
        lambda r, a, c: c.pending_writes.append(("id", "__interrupt__", {})),
        lambda r, a, c: c.checkpoint["versions_seen"].update(
            action_execute={"branch:to:action_execute": "v1"}
        ),
        lambda r, a, c: c.checkpoint["channel_values"].update({"branch:to:model": None}),
        lambda r, a, c: c.checkpoint["channel_values"]["proposed_tool_calls"][0][
            "arguments"
        ].clear(),
        lambda r, a, c: c.config["configurable"].update(checkpoint_id="other"),
    ],
)
def test_requires_complete_matching_success(alter):
    run, action, checkpoint = _evidence()
    assert completed_action_matches(run, action, checkpoint)
    alter(run, action, checkpoint)
    assert not completed_action_matches(run, action, checkpoint)
