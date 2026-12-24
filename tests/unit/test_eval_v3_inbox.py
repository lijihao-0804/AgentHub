"""Synthetic HTTP round trips with the actual ORM queries and feedback/dataset services."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, func, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Session

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_agent_run_workspace_context, get_workspace_context
from apps.api.routes.evaluation_v2 import v2_router
from apps.api.routes.feedback import router
from packages.agent_runtime.models import AgentRun, RunStep
from packages.control_plane.models import AuditLog
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperimentCaseResult,
    InteractiveEpisodeTurn,
)
from packages.evaluation.online import terminal
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.evaluation.service import EvaluationDatasetService
from packages.feedback import online_inbox as inbox
from packages.feedback.models import RunFeedback
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import AgentThread, ThreadTurn

pytestmark = pytest.mark.asyncio
BODY = {"rating": -1, "category": "FACTUAL", "corrected_answer": "synthetic correction"}


def _schema(engine):
    # Only local test tables, with deliberately breakable links.
    metadata = MetaData()
    for model in (
        AgentRun,
        RunStep,
        Policy,
        Sample,
        AgentThread,
        ThreadTurn,
        CoachBinding,
        CoachRequest,
        EvaluationRunBinding,
        EvaluationExperimentCaseResult,
        InteractiveEpisodeTurn,
        SupportPilotBudget,
        RunFeedback,
        AuditLog,
        EvaluationDataset,
        EvaluationDatasetVersion,
        EvaluationDatasetItem,
    ):
        Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    c.name,
                    JSON()
                    if isinstance(c.type, (JSONB, ARRAY)) and engine.name == "sqlite"
                    else c.type,
                    server_default=func.now() if c.name == "created_at" else None,
                )
                for c in model.__table__.columns
            ),
        )
    metadata.create_all(engine)


@pytest.fixture
def case():
    engine = create_engine("sqlite://")
    _schema(engine)
    with Session(engine, expire_on_commit=False) as sql:
        ws, user, thread, run, sample, policy = (uuid4() for _ in range(6))
        now = datetime.now(UTC)
        context = WorkspaceExecutionContext(
            workspace_id=str(ws),
            permissions=inbox.PERMISSIONS,
            organization={
                "organization_id": str(uuid4()),
                "org_role": "member",
                "principal": {"user_id": str(user), "request_id": "req", "trace_id": "trace"},
            },
        )
        sql.add_all(
            [
                Policy(
                    id=policy,
                    workspace_id=ws,
                    sample_rate_bps=10000,
                    salt="synthetic",
                    status="PUBLISHED",
                    published_at=now - timedelta(minutes=1),
                ),
                AgentThread(id=thread, workspace_id=ws, created_by=user, kind="general"),
                AgentRun(
                    id=run,
                    workspace_id=ws,
                    created_by=user,
                    thread_id=thread,
                    agent_version_id=uuid4(),
                    is_evaluation=False,
                    input_text="private question",
                    final_output="private answer",
                    status="FAILED",
                    completed_at=now,
                    started_at=now - timedelta(seconds=1),
                ),
                Sample(
                    id=sample,
                    workspace_id=ws,
                    source_run_id=run,
                    thread_id=str(thread),
                    policy_id=policy,
                    included=True,
                    state="SCORED",
                    scores={"_raw": "private trace"},
                ),
            ]
        )
        sql.commit()
        db = SimpleNamespace(
            add=sql.add,
            add_all=sql.add_all,
            **{
                key: AsyncMock(side_effect=getattr(sql, key))
                for key in ("scalar", "scalars", "execute", "flush", "commit", "rollback", "get")
            },
        )
        state = SimpleNamespace(
            sql=sql,
            db=db,
            ws=ws,
            user=user,
            thread=thread,
            run=run,
            sample=sample,
            policy=policy,
            context=context,
        )
        app = FastAPI()
        app.include_router(v2_router)
        app.include_router(router)

        async def identity():
            return state.context

        async def session():
            return db

        @app.exception_handler(AgentHubError)
        async def error(request, exc):
            return JSONResponse({"code": exc.code}, status_code=exc.status_code)

        app.dependency_overrides[get_workspace_context] = identity
        app.dependency_overrides[get_agent_run_workspace_context] = identity
        app.dependency_overrides[get_db_session] = session
        state.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://test/api/v1/workspaces/{ws}/"
        )
        state.path = "evaluation/online-inbox"
        state.post = f"{state.path}/{sample}/feedback"
        yield state
    engine.dispose()


async def test_review_to_dev_and_replay(case):
    c = case
    async with c.client as api:
        listing = await api.get(c.path)
        assert "private" not in listing.text
        assert listing.json()["items"][0]["signals"] == ["RUN_FAILURE"]
        assert (await api.get(c.path, params={"group": "ordinary"})).json()["items"] == []
        first = (await api.post(c.post, json=BODY)).json()
        assert first["status"] == "PENDING" and first["run_id"] == str(c.run)
        assert (await api.post(c.post, json=BODY)).json() == first
        assert (await api.post(c.post, json={**BODY, "comment": "changed"})).status_code == 409
        assert (await api.post(c.post, json={**BODY, "run_id": str(c.run)})).status_code == 422
        assert (
            await api.post(
                f"runs/{c.run}/feedback", json={**BODY, "client_key": inbox.PREFIX + c.sample.hex}
            )
        ).status_code == 422
        path = f"feedback/{first['id']}"
        review = {"decision": "APPROVED", "expected_version": 1}
        service = EvaluationDatasetService()
        dataset = await service.create_dataset(c.db, context=c.context, name="synthetic")

        async def target(split):
            base = await service.create_version(
                c.db,
                context=c.context,
                dataset_id=dataset.id,
                items=[
                    {
                        "case_key": "seed",
                        "split": split,
                        "category": "RETRIEVAL",
                        "input": {"query": "q"},
                        "expected": {"relevant_chunk_ids": ["synthetic"]},
                        "tags": [],
                        "source_provenance": {"source_kind": "fixture", "source_id": "seed"},
                        "ordinal": 0,
                    }
                ],
            )
            return {
                "dataset_id": str(dataset.id),
                "base_version_id": str(base.id),
                "expected_review_version": 2,
            }

        dev = await target("DEV")
        assert (await api.post(path + "/import-dev", json=dev)).status_code == 409
        assert (await api.post(path + "/review", json=review)).json()["review_version"] == 2
        denied = await api.post(path + "/import-dev", json=await target("HOLDOUT"))
        assert denied.json()["code"] == "FEEDBACK_DEV_ONLY"
        imported = (await api.post(path + "/import-dev", json=dev)).json()
        assert imported["status"] == "DRAFT"
        assert (await api.post(path + "/import-dev", json=dev)).json() == imported
        item = c.sql.scalar(
            select(EvaluationDatasetItem).where(
                EvaluationDatasetItem.dataset_version_id == UUID(imported["id"]),
                EvaluationDatasetItem.category == "KNOWLEDGE_QA",
            )
        )
        assert item.split == "DEV" and item.expected["answer"] == BODY["corrected_answer"]
        assert item.source_provenance["feedback_id"] == first["id"]
        page = await api.get(c.path)
        assert "correction" not in page.text
        assert page.json()["items"][0]["imported_version_id"] == imported["id"]


@pytest.mark.parametrize(
    "deny",
    [
        "coach",
        "revoked",
        "request",
        "evaluation",
        "pilot",
        "prepare",
        "case",
        "turn",
        "binding",
        "owner",
        "secret",
        "input",
        "excluded",
        "wrong_thread",
        "unpublished",
        "workspace",
        "sensitive_output",
        "other_policy",
        "memory",
        "wiki",
        "orphan_turn",
    ],
)
async def test_revalidate_after_selection(case, deny):
    c = case
    async with c.client as api:
        created = (await api.post(c.post, json=BODY)).json()
        feedback = f"feedback/{created['id']}"
        if deny in {"coach", "revoked", "request"}:
            model = CoachRequest if deny == "request" else CoachBinding
            values = (
                {"client_token": "0" * 32}
                if deny == "request"
                else {
                    "conversation_id": uuid4(),
                    "revoked_at": datetime.now(UTC) if deny == "revoked" else None,
                }
            )
            c.sql.add(model(workspace_id=c.ws, thread_id=c.thread, **values))
        elif deny == "other_policy":
            c.sql.add(
                Sample(
                    workspace_id=c.ws,
                    source_run_id=c.run,
                    thread_id=str(c.thread),
                    policy_id=uuid4(),
                    scores={"possible_secret": {"value": 1.0}},
                )
            )
        elif deny == "pilot":
            c.sql.add(SupportPilotBudget(workspace_id=c.ws))
        elif deny in {"case", "turn", "binding", "prepare"}:
            model = {
                "case": EvaluationExperimentCaseResult,
                "turn": InteractiveEpisodeTurn,
                "binding": EvaluationRunBinding,
                "prepare": RunStep,
            }[deny]
            values = (
                {"kind": "PREPARE", "safe_metadata": {"evaluation": True}}
                if deny == "prepare"
                else {}
            )
            c.sql.execute(
                model.__table__.insert().values(workspace_id=c.ws, agent_run_id=c.run, **values)
            )
        elif deny == "owner":
            c.context = WorkspaceExecutionContext.model_validate(
                {
                    **c.context.model_dump(),
                    "organization": {
                        **c.context.organization.model_dump(),
                        "principal": {
                            "user_id": str(uuid4()),
                            "request_id": "other",
                            "trace_id": "other",
                        },
                    },
                }
            )
        else:
            model, key, value = {
                "memory": (AgentRun, "effective_memory_snapshot", {"memory_ids": ["private"]}),
                "wiki": (AgentRun, "effective_wiki_publications", [{"id": "restricted"}]),
                "orphan_turn": (AgentRun, "thread_turn_id", uuid4()),
                "input": (AgentRun, "input_text", "password=synthetic"),
                "sensitive_output": (AgentRun, "final_output", "Bearer synthetic123"),
                "secret": (Sample, "scores", {"possible_secret": {"value": 1.0}}),
                "wrong_thread": (Sample, "thread_id", str(uuid4())),
                "evaluation": (AgentRun, "is_evaluation", True),
                "excluded": (Sample, "included", False),
                "workspace": (Sample, "workspace_id", uuid4()),
                "unpublished": (Policy, "status", "DRAFT"),
            }[deny]
            setattr(
                c.sql.get(model, {AgentRun: c.run, Sample: c.sample, Policy: c.policy}[model]),
                key,
                value,
            )
        c.sql.commit()
        assert (await api.get(c.path, params={"group": "all"})).json()["items"] == []
        assert (await api.post(c.post, json=BODY)).status_code == 404
        assert "synthetic correction" not in (await api.get(f"runs/{c.run}/feedback")).text
        assert (
            await api.post(
                feedback + "/review", json={"expected_version": 1, "decision": "APPROVED"}
            )
        ).status_code == 404
        assert (
            await api.post(
                feedback + "/import-dev",
                json={
                    "dataset_id": str(uuid4()),
                    "base_version_id": str(uuid4()),
                    "expected_review_version": 1,
                },
            )
        ).status_code == 404
        if deny in {"coach", "revoked", "request"}:
            assert not c.sql.scalar(select(AgentRun.id).where(*terminal._eligible_runs(c.ws)))
            c.db.scalar.reset_mock()
            await terminal.observe(c.db, c.ws, c.run)
            c.db.scalar.assert_not_awaited()


async def test_limits_groups_and_authorization(case):
    c = case
    run = c.sql.get(AgentRun, c.run)
    run.status = "SUCCEEDED"
    c.sql.commit()
    async with c.client as api:
        assert (await api.get(c.path)).json()["items"] == []
        assert (await api.get(c.path, params={"group": "ordinary"})).json()["items"][0][
            "signals"
        ] == []
        for invalid in ({"group": "raw"}, {"limit": 101}, {"offset": -1}):
            assert (await api.get(c.path, params=invalid)).status_code == 422
        run.status = "NEEDS_ATTENTION"
        c.sql.commit()
        assert (await api.get(c.path)).json()["items"][0]["signals"] == ["NEEDS_ATTENTION"]
        assert terminal.observation(run, None)["run_failure"] is None
        for missing in inbox.PERMISSIONS:
            c.context = c.context.model_copy(update={"permissions": inbox.PERMISSIONS - {missing}})
            assert (await api.get(c.path)).status_code == 403
            assert (await api.post(c.post, json=BODY)).status_code == 403


async def test_legacy_key_cannot_export_foreign_source(case):
    c = case
    c.sql.get(AgentRun, c.run).created_by = uuid4()
    c.sql.commit()
    async with c.client as api:
        created = await api.post(f"runs/{c.run}/feedback", json={**BODY, "client_key": "normal"})
        path = "feedback/" + created.json()["id"]
        assert (
            await api.post(path + "/review", json={"expected_version": 1, "decision": "APPROVED"})
        ).status_code == 200
        blocked = await api.post(
            path + "/import-dev",
            json={
                "dataset_id": str(uuid4()),
                "base_version_id": str(uuid4()),
                "expected_review_version": 2,
            },
        )
        assert blocked.json()["code"] == "FEEDBACK_NOT_FOUND"


async def test_pagination_dummy_score_and_legacy_negative(case):
    c = case
    c.sql.get(AgentRun, c.run).status = "SUCCEEDED"
    c.sql.get(Sample, c.sample).scores = {"empty_output": {"status": "AVAILABLE", "value": 1.0}}
    second = uuid4()
    c.sql.add_all(
        [
            Policy(
                id=second,
                workspace_id=c.ws,
                sample_rate_bps=10000,
                status="PUBLISHED",
                published_at=datetime.now(UTC) - timedelta(minutes=1),
            ),
            Sample(
                workspace_id=c.ws,
                source_run_id=c.run,
                policy_id=second,
                thread_id=str(c.thread),
                included=True,
                state="SCORED",
                scores={},
            ),
        ]
    )
    c.sql.commit()
    async with c.client as api:
        page = (await api.get(c.path)).json()
        assert len(page["items"]) == 1 and page["items"][0]["signals"] == ["EMPTY_OUTPUT"]
        assert (
            await api.post(
                f"runs/{c.run}/feedback",
                json={"rating": -1, "category": "OTHER", "client_key": "manual"},
            )
        ).status_code == 201
        first, second = [
            (await api.get(c.path, params={"limit": 1, "offset": i})).json() for i in range(2)
        ]
        assert first["has_more"] and not second["has_more"]
        assert first["items"][0]["sample_id"] != second["items"][0]["sample_id"]
        assert all("NEGATIVE_FEEDBACK" in p["items"][0]["signals"] for p in [first, second])
