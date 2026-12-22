"""HTTP contract over synthetic workspaces. Execute the route's own SQL in memory."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.orm import Session

from apps.api.routes import voice_evaluation as route
from packages.control_plane.rbac import EVALUATION_READ
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation import voice_snapshot
from packages.evaluation.metrics import MetricValue
from packages.voice.models import VoiceTurn

pytestmark = pytest.mark.asyncio
A, B = uuid4(), uuid4()
V1, V2, OFFLINE = uuid4(), uuid4(), uuid4()
P1, P2, P3 = "0123456789abcdef" * 4, "b" * 64, "c" * 64
QUERIES = ["agent_version_id", "profile_hash", "VoiceTurn"]


def _benchmark(version, profile):
    audio = dict(
        pairs=2, errors=1, chars=35, terms=4, term_hits=3, number_changed=0, negation_changed=1
    )
    return dict(
        agent_version_id=str(version),
        profile_hash=profile,
        build="a" * 40,
        experiment_id=str(uuid4()),
        dataset_hash="d" * 64,
        evaluator_hash="e" * 64,
        seal_id=uuid4().hex + uuid4().hex,
        total=6,
        passed=3,
        failed=1,
        uncertain=1,
        errors=1,
        technical_total=3,
        technical_passed=2,
        route_correct=4,
        confusion=[[2, 1, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1]],
        asr=audio,
        tts=dict(audio, errors=0, term_hits=4, negation_changed=0),
        gate="insufficient",
        reasons=["sample"],
    )


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(route.router)
    state = SimpleNamespace(
        workspace=A,
        permissions={EVALUATION_READ},
        queries=[],
        reports={
            A: [_benchmark(V1, P1), _benchmark(V1, P2), _benchmark(OFFLINE, P3)],
            B: [_benchmark(V1, P1)],
        },
    )
    state.read = Mock(side_effect=state.reports.__getitem__)
    monkeypatch.setattr(route, "read_benchmarks", state.read)

    async def context():
        return WorkspaceExecutionContext(
            workspace_id=str(state.workspace),
            permissions=state.permissions,
            organization=dict(
                principal=dict(request_id="report", trace_id="test", user_id=str(uuid4())),
                organization_id=str(uuid4()),
                org_role="MEMBER",
            ),
        )

    app.dependency_overrides[route.get_agent_run_workspace_context] = context
    # The SQLite test table needs JSON instead of PostgreSQL JSONB. No changes to
    # the mapped table, global dialect compilers or the application's schema.
    engine = create_engine("sqlite://")
    table = Table(
        VoiceTurn.__tablename__,
        MetaData(),
        *(
            Column(c.name, JSON if c.name == "metrics" else c.type)
            for c in VoiceTurn.__table__.columns
        ),
    )
    table.create(engine)
    now = datetime.now(UTC)

    def add(
        workspace=A, version=V1, profile=P1, *, age=1, status="SUCCEEDED", amount=None, **metrics
    ):
        turn_id = uuid4()
        with engine.begin() as conn:
            conn.execute(
                table.insert().values(
                    id=turn_id,
                    workspace_id=workspace,
                    agent_version_id=version,
                    profile_hash=profile,
                    created_at=now - timedelta(minutes=age),
                    status=status,
                    estimated_cny=amount,
                    metrics={"transcript": "PRIVATE", **metrics},
                )
            )
        return str(turn_id)

    @asynccontextmanager
    async def factory():
        with Session(engine) as db:

            async def scalars(stmt):
                state.queries.append(stmt.column_descriptions[0]["name"])
                return db.scalars(stmt)

            yield SimpleNamespace(scalars=scalars)

    app.state.db_session_factory = factory

    async def get(workspace=A, params=None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.get(
                f"/api/v1/workspaces/{workspace}/evaluations/voice", params=params
            )

    state.get, state.add = get, add
    try:
        yield state
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "bad",
    ["", P1[:-1], P1 + "a", P1.upper(), P1[:-1] + "g", P1 + "\n", " " + P1, "０" * 64],
)
async def test_profile_hash_is_exact_lowercase_ascii_hex(api, bad):
    response = await api.get(params={"profile_hash": bad})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not api.queries
    api.read.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    ["PRIVATE_PROFILE_TEXT", P1.upper(), P1[:-1], P1 + "a", P1[:-1] + "\n", "０" * 64, None],
)
async def test_malformed_stored_profile_never_leaves_report_but_failure_still_counts(api, bad):
    api.reports[A] = [_benchmark(OFFLINE, bad), _benchmark(V1, P1)]
    api.add(profile=bad, status="FAILED", age=1)
    valid_id = api.add(profile=P1, age=2)
    response = await api.get()
    assert response.status_code == 200
    data = response.json()
    assert data["profiles"] == [P1]
    assert data["versions"] == [str(V1)]
    assert data["benchmarks"] == [api.reports[A][1]]
    assert [(t["turn_id"], t["profile_hash"]) for t in data["turns"]] == [(valid_id, P1)]
    assert [c["profile_hash"] for c in data["cohorts"]] == [P1]
    assert "PRIVATE" not in response.text
    assert data["total"] == 2 and data["statuses"] == {"FAILED": 1, "SUCCEEDED": 1}
    assert data["metrics"]["voice_completion_rate"]["value"] == 0.5


@pytest.mark.parametrize("other", [P1, P2])
async def test_duplicate_profile_is_never_last_value_wins(api, other):
    response = await api.get(params=[("profile_hash", P1), ("profile_hash", other)])
    assert response.status_code == 422
    assert not api.queries
    api.read.assert_not_called()


@pytest.mark.parametrize("wrong_workspace", [False, True])
async def test_access_denied_before_online_or_offline_read(api, wrong_workspace):
    if not wrong_workspace:
        api.permissions = {"agent_run"}
    response = await api.get(B if wrong_workspace else A, {"profile_hash": P1})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert not api.queries
    api.read.assert_not_called()


async def test_same_profile_and_version_do_not_join_different_workspaces(api):
    rows = {ws: api.add(ws) for ws in (A, B)}
    params = {"profile_hash": P1, "agent_version_id": str(V1)}
    for workspace in (A, B, A):
        api.workspace = workspace
        response = await api.get(workspace, params)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        assert "PRIVATE" not in response.text
        data = response.json()
        assert data["benchmarks"] == [api.reports[workspace][0]]
        assert data["total"] == 1 and data["turns"][0]["turn_id"] == rows[workspace]
        assert [c["total"] for c in data["cohorts"]] == [1]
        assert data["metrics"]["voice_technical_pass_rate"]["value"] is None
    assert api.read.call_args_list == [call(A), call(B), call(A)]
    assert api.queries == QUERIES * 3


async def test_filtered_online_rows_do_not_slice_the_independent_experiment(api):
    params = dict(
        hours=24,
        status="SUCCEEDED",
        intent="tech",
        interview_mode="project",
        agent_version_id=str(V1),
        profile_hash=P1,
    )
    labels = dict(intent="tech", interview_mode="project")
    wanted = api.add(
        **labels,
        first_sound_ms=782,
        endpoint_ms=108,
        server_audio_ms=604,
        usage_complete=True,
        amount=0.025,
    )
    api.add(version=V2, **labels)
    api.add(profile=P2, **labels)
    api.add(age=60 * 25, **labels)
    api.add(status="FAILED", **labels)
    api.add(intent="social", interview_mode="project")
    api.add(intent="tech", interview_mode="interview")
    api.add(B, profile="9" * 64, **labels)
    response = await api.get(params=params)
    assert response.status_code == 200
    body = response.json()
    assert set(body["versions"]) == {str(V1), str(V2), str(OFFLINE)}
    assert set(body["profiles"]) == {P1, P2, P3}
    assert body["benchmarks"] == [api.reports[A][0]]
    assert body["total"] == 1 and body["limited"] is False
    assert body["hours"] == 24 and body["generated_at"]
    assert body["statuses"] == {"SUCCEEDED": 1} and body["intents"] == {"tech": 1}
    assert [t["turn_id"] for t in body["turns"]] == [wanted]
    (cohort,) = body["cohorts"]
    assert cohort == dict(
        agent_version_id=str(V1),
        profile_hash=P1,
        total=1,
        success=1,
        first_p50_ms=782,
        first_p95_ms=782,
        first_n=1,
        failure_rate=0,
        server_p50_ms=604,
        mean_cost_cny=0.025,
        gate="insufficient",
        reasons=["sample"],
    )
    assert type(cohort["success"]) is int and type(cohort["first_n"]) is int
    assert api.queries == QUERIES


async def test_benchmark_only_version_and_empty_online_window(api):
    api.add()
    params = dict(agent_version_id=str(OFFLINE), hours=720, status="CANCELLED")
    data = (await api.get(params=params)).json()
    assert data["benchmarks"] == [api.reports[A][-1]]
    assert not data["cohorts"] and not data["turns"] and data["total"] == 0
    assert data["metrics"]["voice_first_sound_p50_ms"]["value"] is None


async def test_profile_alone_spans_versions_without_narrowing_options(api):
    another = _benchmark(V2, P1)
    api.reports[A].append(another)
    api.add()
    api.add(version=V2, age=2)
    api.add(profile="0" * 64)
    api.add(profile="1" * 64, status="RESERVED")
    api.add(profile="2" * 64, age=60 * 25)
    data = (await api.get(params={"profile_hash": P1})).json()
    assert sorted(data["profiles"]) == sorted([P1, P2, P3, "0" * 64])
    assert data["benchmarks"] == [api.reports[A][0], another]
    assert data["total"] == 2
    assert {c["agent_version_id"] for c in data["cohorts"]} == {str(V1), str(V2)}
    assert all(t["profile_hash"] == P1 for t in data["turns"])


async def test_no_report_root_keeps_online_response_available(api, monkeypatch):
    monkeypatch.delenv("AGENTHUB_VOICE_EVALUATION_DIR", raising=False)
    monkeypatch.setattr(route, "read_benchmarks", voice_snapshot.read_benchmarks)
    api.add()
    response = await api.get()
    assert response.status_code == 200
    data = response.json()
    assert data["profiles"] == [P1] and data["versions"] == [str(V1)]
    assert data["benchmarks"] == [] and data["total"] == 1


async def test_recent_cohort_cap_does_not_truncate_rows_or_filter_options(api):
    api.reports[A] = []
    profiles = [f"{i:064x}" for i in range(13)]
    for age, profile in enumerate(profiles, 1):
        api.add(profile=profile, age=age)
    api.add(profile=profiles[0], age=30)
    data = (await api.get()).json()
    assert data["total"] == 14 and data["benchmarks"] == []
    assert set(data["profiles"]) == set(profiles)
    assert [c["profile_hash"] for c in data["cohorts"]] == profiles[:12]
    first = data["cohorts"][0]
    assert first["total"] == 2 and first["first_n"] == 0
    for key in ("first_p50_ms", "first_p95_ms", "server_p50_ms", "mean_cost_cny"):
        assert first[key] is None


async def test_http_metric_projection_pairs_only_evidence_from_same_turn(api):
    api.add(endpoint_ms=10, first_sound_ms=930)
    api.add(endpoint_ms=500)
    api.add(first_sound_ms=300)
    api.add(status="CANCELLED", local_silence_ms=17)
    metrics = (await api.get()).json()["metrics"]
    for suffix in (
        "endpoint_p50_ms",
        "endpoint_p95_ms",
        "combined_p50_ms",
        "combined_p95_ms",
        "local_silence_p95_ms",
        "coaching_relevant_rate",
        "coaching_repeat_rate",
        "coaching_depth_rate",
        "coaching_practical_rate",
        "fact_corrected_rate",
        "usage_complete_rate",
    ):
        name = "voice_" + suffix
        assert metrics[name]["name"] == name
        assert set(metrics[name]) == set(MetricValue.__dataclass_fields__)
    for key in ("voice_combined_p50_ms", "voice_combined_p95_ms"):
        assert metrics[key]["sample_count"] == 1 and metrics[key]["value"] == 940
    assert metrics["voice_local_silence_p95_ms"]["value"] == 17


async def test_online_coaching_and_correction_use_their_own_denominators(api):
    api.add(
        intent="tech",
        interview_mode="project",
        usage_complete=True,
        fact_corrected=False,
        coaching_relevant=True,
        coaching_repeat=False,
        coaching_depth=True,
        coaching_practical=True,
    )
    api.add(intent="tech", interview_mode="answer", usage_complete=True, fact_corrected=True)
    api.add(
        intent="tech",
        interview_mode="answer",
        usage_complete=True,
        practice_finished=True,
        fact_corrected=False,
    )
    api.add(status="FAILED", usage_complete=False, interview_mode="project", coaching_repeat=True)
    metrics = (await api.get()).json()["metrics"]
    for key, expected in (
        ("coaching_relevant", 1),
        ("coaching_repeat", 0),
        ("coaching_depth", 1),
        ("coaching_practical", 1),
        ("fact_corrected", 1),
    ):
        result = metrics[f"voice_{key}_rate"]
        assert result["value"] == expected and result["sample_count"] == 1
    usage = metrics["voice_usage_complete_rate"]
    assert usage["sample_count"] == 4 and usage["value"] == 0.75
