"""Synthetic, content-free evidence on the live report path."""

import json
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request, Response

from apps.api.routes import voice_evaluation as route
from packages.control_plane.rbac import EVALUATION_READ
from packages.evaluation.online.voice import continuity_metrics, summarize_voice
from packages.evaluation.voice_cohorts import session_evidence


def turn(status="SUCCEEDED", **metrics):
    return {"status": status, "metrics": metrics}


def test_interruption_requires_playback_cancel_and_same_turn_mute():
    def cancel(sound, mute, reason="cancelled"):
        return turn("CANCELLED", failure_code=reason, first_sound_ms=sound, local_silence_ms=mute)

    rows = [
        cancel(0, 0),
        cancel(120000, 100),
        cancel(3, None),
        cancel(3, True),
        cancel(3, 5001),
        cancel(True, 99),
        cancel(120001, 99),
        cancel(None, 99),
        cancel(4, 99, "disconnect"),
        cancel(4, 99, "revoked"),
        turn(first_sound_ms=15, local_silence_ms=99),
    ]
    report = continuity_metrics(rows, 1)
    sound = report["voice_cancelled_first_sound_p50_ms"]
    assert sound["value"] == 3 and sound["sample_count"] == 5 and sound["details"]["eligible"] == 8
    for rank in (50, 95):
        metric = report[f"voice_interruption_p{rank}_ms"]
        assert metric["value"] == rank
        assert metric["sample_count"] == 2 and metric["details"]["eligible"] == 5
    assert continuity_metrics([cancel(3, None)], 1)["voice_interruption_p50_ms"]["reason"] == (
        "client_mute_required"
    )


def test_server_markers_do_not_establish_playout_or_outcomes():
    rows = [
        turn(
            introduction=True,
            server_audio_ms=100,
            expert_audio_ms=200,
            script_matched=True,
            practice_finished=True,
            first_phrase_ms=42,
        )
    ]
    legacy = summarize_voice(rows)
    assert legacy["voice_expert_handoff_p95_ms"]["value"] == 100
    assert legacy["voice_first_sound_p50_ms"]["value"] is None
    report = continuity_metrics(rows, 1)
    assert not legacy.keys() & report.keys()
    for key in (
        "first_useful_ms",
        "playout_gap_ms",
        "session_task_success_rate",
        "text_voice_delta",
    ):
        metric = report["voice_" + key]
        assert metric["status"] == "NOT_AVAILABLE" and metric["reason"]
        assert metric["value"] is None and metric["sample_count"] == 0
        assert metric["details"]["eligible"] == 1
    assert all(m["status"] == "NOT_APPLICABLE" for m in continuity_metrics([], 0).values())


@pytest.mark.parametrize("delay", [0, -1])
def test_only_a_later_successful_review_counts(delay):
    now = datetime.now(UTC)
    key = (uuid4(),)
    observed = session_evidence(
        [
            (key, now, turn(practice_finished=False)),
            (key, now + timedelta(seconds=delay), turn(practice_finished=True)),
            (key, now + timedelta(seconds=1), turn("FAILED", practice_finished=True)),
        ]
    )
    assert observed["practice"] == 1 and observed["practice_to_review"] == 0
    assert observed["repeat_checked"] == 0


@pytest.mark.asyncio
async def test_route_groups_private_identity_before_recent_limit(monkeypatch):
    now = datetime.now(UTC)
    ws, subject, conversation, thread, version = (uuid4() for _ in range(5))
    profile = "a" * 64

    def row(age, status="SUCCEEDED", **metrics):
        return SimpleNamespace(
            id=uuid4(),
            workspace_id=ws,
            subject_id=subject,
            conversation_id=conversation,
            thread_id=thread,
            agent_version_id=version,
            profile_hash=profile,
            created_at=now - timedelta(seconds=age),
            status=status,
            estimated_cny=None,
            metrics={"transcript": "PRIVATE", "interview_mode": "project", **metrics},
        )

    rows = [row(0, practice_finished=True), row(1, "UNKNOWN_OUTCOME", practice_finished=True)]
    for field in ("subject_id", "conversation_id", "thread_id", "agent_version_id", "profile_hash"):
        other = row(2, practice_finished=False)
        setattr(other, field, "b" * 64 if field == "profile_hash" else uuid4())
        rows.append(other)
    invalid = row(3, practice_finished=False)
    invalid.profile_hash = "PRIVATE"
    rows.append(invalid)
    rows.extend(row(i) for i in range(4, 54))
    rows.append(row(55, practice_finished=False, coaching_repeat=True))
    rows.append(row(56, practice_finished=False, coaching_repeat=False))
    results = iter(([version], [profile], rows))

    async def scalars(_):
        return next(results)

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace(scalars=scalars)

    monkeypatch.setattr(route, "get_db_session_factory", lambda _: factory)
    monkeypatch.setattr(route, "read_benchmarks", lambda _: [])
    monkeypatch.setattr(route, "workspace_scope", lambda _: nullcontext())
    request = Request({"type": "http", "query_string": b""})
    context = SimpleNamespace(workspace_id=ws, permissions={EVALUATION_READ})
    data = await route.voice_summary(ws, request, Response(), context)
    assert len(data["turns"]) == 50
    assert data["continuity"] == dict(
        sessions=6,
        covered_turns=len(rows) - 1,
        multi_turn=1,
        with_non_success=1,
        practice=6,
        practice_to_review=1,
        repeat_checked=1,
        repeat_detected=1,
    )
    assert data["metrics"]["voice_session_task_success_rate"]["details"]["eligible"] == 6
    assert all(str(v) not in json.dumps(data) for v in (subject, conversation, thread, "PRIVATE"))
