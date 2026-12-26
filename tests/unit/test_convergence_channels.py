"""Synthetic SQLite ledger and Coach chains. No transport or provider."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table

from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.evaluation.models import EvaluationExperimentCaseResult, InteractiveEpisodeTurn
from packages.evaluation.online.ui_channels import ui_channels
from packages.evaluation.online.voice_channels import voice_channels
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.voice.models import VoiceTurn
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]
pytestmark = pytest.mark.asyncio
START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(hours=1)


@pytest.fixture
def channel(store):
    s = store
    s.workspace = s.rows[CoachBinding]["workspace_id"]
    metadata = MetaData()
    for model, names in (
        (
            VoiceTurn,
            "id workspace_id agent_version_id thread_id subject_id conversation_id "
            "status metrics created_at",
        ),
        (
            RunStep,
            "id workspace_id agent_run_id kind status sequence_number safe_metadata coach_view",
        ),
        (AgentRunEvent, "workspace_id agent_run_id sequence event_type"),
        (SupportPilotBudget, "workspace_id"),
        (EvaluationRunBinding, "workspace_id agent_run_id"),
        (EvaluationExperimentCaseResult, "workspace_id agent_run_id"),
        (InteractiveEpisodeTurn, "workspace_id agent_run_id"),
    ):
        if model in s.tables:
            continue
        s.tables[model] = Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    k,
                    JSON(none_as_null=True)
                    if k in {"metrics", "safe_metadata", "coach_view"}
                    else model.__table__.c[k].type,
                )
                for k in names.split()
            ),
        )
    metadata.create_all(s.engine)
    with s.engine.begin() as db:
        db.execute(
            s.tables[AgentRunEvent]
            .insert()
            .values(
                workspace_id=s.workspace, agent_run_id=s.run, sequence=1, event_type="run.completed"
            )
        )
        db.execute(
            s.tables[AgentRun]
            .update()
            .values(
                completed_at=START,
                status="SUCCEEDED",
                tool_call_count=0,
                final_output="private answer",
            )
        )
    return s


async def _counts(s, reader, **window):
    async with s.factory() as session:
        result = await reader(
            session, workspace_id=s.workspace, **({"start": START, "end": END} | window)
        )
    for marker in ("private", "question", str(s.run), str(s.workspace), s.token):
        assert marker not in str(result)
    assert result["sampled"] == result["eligible"]
    for key in ("evaluation_sampled", "evaluation_dispatched", "human_labels", "simulated_labels"):
        assert result[key] is None
    return result


def _voice(s, status, metrics, **extra):
    binding = s.rows[CoachBinding]
    row = {k: binding[k] for k in ("workspace_id", "thread_id", "subject_id", "conversation_id")}
    row.update(
        id=uuid4(),
        agent_version_id=s.rows[AgentRun]["agent_version_id"],
        status=status,
        created_at=START,
        metrics=metrics,
    )
    with s.engine.begin() as db:
        db.execute(s.tables[VoiceTurn].insert(), row | extra)


async def test_voice_terminal_outcomes_and_rules_have_separate_denominators(channel):
    s = channel
    _voice(
        s,
        "SUCCEEDED",
        dict(
            interview_mode="project",
            project_probe_pass=False,
            expert_called=True,
            first_sound_ms=0,
            output_bytes=3200,
            answer="private",
        ),
    )
    _voice(s, "SUCCEEDED", dict(reference_intent="tech", fact_pass=True))
    _voice(s, "SUCCEEDED", dict(interview_mode="project", project_probe_pass=1, human_label=True))
    _voice(s, "FAILED", dict(failure_code="upstream", project_probe_pass=True))
    _voice(s, "CANCELLED", dict(failure_code="disconnect"))
    _voice(s, "CANCELLED", dict(failure_code="setup"))
    _voice(s, "UNKNOWN_OUTCOME", {})
    _voice(s, "RESERVED", {})
    _voice(s, "SUCCEEDED", {}, created_at=END)
    _voice(s, "SUCCEEDED", {}, workspace_id=uuid4())
    result = await _counts(s, voice_channels)
    assert result["reservations"] == 8 and result["eligible"] == 7
    assert result["succeeded"] == 3 and result["lost"] == 2
    assert result["cancelled"] == result["failed"] == result["pending"] == 1
    assert result["judgeable"] == 2 and result["project_passed"] == 0
    assert result["fact_passed"] == result["playback_observed"] == 1
    assert result["provider_dispatch_observed"] == result["setup_aborted"] == 1
    assert result["provider_dispatch_unknown"] == 5
    assert result["dispatched"] == 1


async def test_voice_mismatched_identity_is_not_an_observation(channel):
    for key in ("subject_id", "thread_id", "conversation_id", "agent_version_id"):
        _voice(
            channel, "SUCCEEDED", dict(reference_intent="tech", fact_pass=True), **{key: uuid4()}
        )
    result = await _counts(channel, voice_channels)
    assert result["unlinked"] == 4 and result["eligible"] == 0
    assert result["fact_passed"] is None


def _step(s, sequence, outcome, *, view=False, **extra):
    metadata = {"ui_status_v1": outcome} if outcome else {}
    if outcome == "delivered":
        metadata["ui_delivery"] = "accepted"
    row = dict(
        id=uuid4(),
        workspace_id=s.workspace,
        agent_run_id=s.run,
        kind="MODEL",
        sequence_number=sequence,
        status="SUCCEEDED",
        safe_metadata=metadata,
        coach_view={"v": 1, "blocks": [{"type": "animation", "problem_id": 146}]} if view else None,
    )
    with s.engine.begin() as db:
        db.execute(s.tables[RunStep].insert(), row | extra)


async def test_ui_last_model_only_no_browser_inference_or_stale_resurrection(channel):
    s = channel
    _step(s, 1, "planned_missing")
    _step(s, 2, "delivered", view=True)
    _step(s, 3, "invalid", workspace_id=uuid4())
    _step(s, 4, "invalid", kind="TOOL_EXECUTE")
    result = await _counts(s, ui_channels)
    assert result["eligible"] == result["judgeable"] == result["delivered"] == 1
    assert result["dispatched"] == 1 and result["lost"] == 0
    assert result["browser_rendered"] is None
    assert (await _counts(s, ui_channels, start=START + timedelta(seconds=1)))["eligible"] == 0
    _step(s, 5, None)
    result = await _counts(s, ui_channels)
    assert result["delivered"] == result["eligible"] == 0
    assert result["coach_without_ui_receipt"] == 1


@pytest.mark.parametrize("outcome", ["planned_missing", "invalid", "unsupported", "not_requested"])
async def test_ui_negative_receipts(channel, outcome):
    _step(channel, 1, outcome)
    result = await _counts(channel, ui_channels)
    assert result[outcome] == 1
    assert result["judgeable"] == result["eligible"] == int(outcome != "not_requested")
    assert result["delivered"] == 0


async def test_both_channels_hide_revoked_and_do_not_infer_from_missing_steps(channel):
    s = channel
    _voice(s, "SUCCEEDED", dict(reference_intent="tech", fact_pass=True))
    _step(s, 1, "delivered")
    assert (await _counts(s, ui_channels))["inconsistent"] == 1
    with s.engine.begin() as db:
        db.execute(s.tables[CoachBinding].update().values(revoked_at=END))
    for reader in (voice_channels, ui_channels):
        result = await _counts(s, reader)
        assert result["eligible"] == result["judgeable"] == 0
        assert result["revoked"] == 1


async def test_ui_excludes_evaluation_and_rejects_missing_request(channel):
    s = channel
    _step(s, 1, "delivered", view=True)
    with s.engine.begin() as db:
        db.execute(s.tables[CoachRequest].delete())
    assert (await _counts(s, ui_channels))["unlinked"] == 1
    _step(s, 2, None, kind="PREPARE", safe_metadata={"evaluation": True})
    result = await _counts(s, ui_channels)
    assert result["unlinked"] == result["eligible"] == 0


@pytest.mark.parametrize(
    "changes,field",
    [
        ({"status": "FAILED"}, "failed"),
        ({"status": "NEEDS_ATTENTION"}, "needs_attention"),
        ({"tool_call_count": 1}, "inconsistent"),
        ({"final_output": None}, "inconsistent"),
        ({"resolved_spec_hash": "c" * 64}, "unlinked"),
        ({"thread_turn_id": uuid4()}, "unlinked"),
        ({"created_by": uuid4()}, "unlinked"),
    ],
)
async def test_ui_incomplete_chains_never_count_as_delivery(channel, changes, field):
    s = channel
    _step(s, 1, "delivered", view=True)
    with s.engine.begin() as db:
        db.execute(s.tables[AgentRun].update().values(**changes))
        if "status" in changes:
            db.execute(s.tables[AgentRunEvent].update().values(event_type="run.failed"))
    counts = await _counts(s, ui_channels)
    assert counts[field] == 1 and counts["judgeable"] == counts["delivered"] == 0
    assert counts["lost"] == 0 and counts["browser_lost"] is None


async def test_absent_voice_evidence_and_simulation_are_not_listener_labels(channel):
    _voice(
        channel,
        "SUCCEEDED",
        dict(
            interview_mode="interview",
            simulated=True,
            reference_intent="tech",
            fact_pass=True,
            first_sound_ms=1,
        ),
    )
    report = await _counts(channel, voice_channels)
    assert report["judgeable"] == report["playback_observed"] == 0
    assert report["project_passed"] is report["fact_passed"] is None


async def test_voice_output_proves_dispatch_even_without_timing(channel):
    _voice(channel, "CANCELLED", dict(failure_code="disconnect"))
    assert (await _counts(channel, voice_channels))["dispatched"] is None
    _voice(channel, "CANCELLED", dict(output_bytes=3200))
    report = await _counts(channel, voice_channels)
    assert report["dispatched"] == report["provider_dispatch_unknown"] == 1
    assert report["playback_observed"] == 0


async def test_ui_model_dispatch_survives_missing_terminal_but_not_delivery(channel):
    s = channel
    _step(s, 1, "delivered", view=True)
    with s.engine.begin() as db:
        db.execute(s.tables[AgentRunEvent].delete())
    report = await _counts(s, ui_channels)
    assert report["dispatched"] == report["lost"] == 1
    assert report["judgeable"] == report["delivered"] == 0
    assert report["browser_lost"] is None
