"""Synthetic in-memory calibration API and profile lifecycle, no provider or shared DB."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from apps.api.routes.judge_calibration import (
    get_agent_run_workspace_context,
    get_db_session,
    router,
)
from packages.control_plane.enums import OrganizationRole, WorkspaceRole
from packages.control_plane.models import (
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion
from packages.evaluation.calibration.reviews import ReviewService
from packages.evaluation.calibration.service import CalibrationService
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.service import EvaluationProfileService, require_calibrated_scorers


class MemorySession:
    """Use actual ORM queries with SQLite storage and restore timezone dropped by SQLite."""

    def __init__(self, db):
        self.db = db
        self.add = db.add

    async def execute(self, query):
        return self.db.execute(query)

    async def scalar(self, query):
        row = self.db.scalar(query)
        if isinstance(row, JudgeCalibrationRun) and row.next_check_at:
            row.next_check_at = row.next_check_at.replace(tzinfo=UTC)
        return row

    async def scalars(self, query):
        return self.db.scalars(query)

    async def flush(self):
        self.db.flush()

    async def commit(self):
        self.db.commit()
        self.db.expunge_all()

    async def rollback(self):
        self.db.rollback()


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with Session(engine, expire_on_commit=False) as db:
        for model in (
            EvaluationProfile,
            EvaluationProfileVersion,
            RubricVersion,
            JudgeCalibrationRun,
        ):
            table = model.__table__
            numeric = {"revision", "reference_required"}
            columns = ", ".join(
                f'"{c.name}" {"INTEGER" if c.name in numeric else "TEXT"}' for c in table.columns
            )
            db.connection().exec_driver_sql(
                f"CREATE TABLE {table.name} ({columns}, PRIMARY KEY(id))"
            )
        yield MemorySession(db)
    engine.dispose()


async def _seed_workspace(session, ws, *developers):
    for model in (User, Organization, OrganizationMembership, Workspace, WorkspaceMembership):
        model.__table__.create(session.db.connection())

    # Keep the calibration creator separate from the organization owner: only
    # the workspace role should give the creator evaluation management access.
    org, admin = uuid4(), uuid4()
    for actor in (admin, *developers):
        email = f"{actor}@example.invalid"
        session.add(
            User(
                id=actor,
                email=email,
                normalized_email=email,
                password_hash="unused",
                is_active=True,
            )
        )
    await session.flush()
    session.add(Organization(id=org, name="synthetic", created_by=admin))
    await session.flush()
    session.add(Workspace(id=ws, organization_id=org, name="synthetic"))
    for actor in (admin, *developers):
        role = OrganizationRole.OWNER if actor == admin else OrganizationRole.MEMBER
        session.add(OrganizationMembership(organization_id=org, user_id=actor, role=role))
    await session.flush()
    for actor in developers:
        session.add(
            WorkspaceMembership(
                organization_id=org, workspace_id=ws, user_id=actor, role=WorkspaceRole.DEVELOPER
            )
        )
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [False, True])
async def test_gold_lifecycle(session, bad):
    ws, owner, one, two, third = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    await _seed_workspace(session, ws, owner, one, two, third)
    ctx = SimpleNamespace(workspace_id=str(ws), user_id=str(owner), permissions={EVALUATION_READ})
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[get_agent_run_workspace_context] = lambda: ctx

    @app.exception_handler(AgentHubError)
    async def handle(request: Request, exc: AgentHubError):
        return JSONResponse({"code": exc.code}, status_code=exc.status_code)

    profiles = EvaluationProfileService(session)
    scorer = {"type": "SEMANTIC_JUDGE", "id": "judge", "role": "DIAGNOSTIC"}
    draft = await profiles.create_draft(
        workspace_id=ws,
        created_by=owner,
        name="synthetic",
        domain="synthetic",
        config={"scorers": [scorer]},
    )
    await profiles.publish(workspace_id=ws, version_id=draft.id)
    scorer["role"] = "REQUIRED"

    async def publish(binding):
        version = await profiles.create_draft(
            workspace_id=ws,
            created_by=owner,
            profile_id=draft.profile_id,
            config={"scorers": [scorer]},
            evidence_requirements={"semantic_calibrations": binding},
        )
        return await profiles.publish(workspace_id=ws, version_id=version.id)

    with pytest.raises(AgentHubError, match="calibrated"):
        await publish({})

    base = f"/api/v1/workspaces/{ws}/evaluation"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        rubric = {"name": "quality", "version": "v1", "dimensions": {"correct": "match"}}
        rubrics = base + "/calibration-rubrics"
        assert (await client.post(rubrics, json=rubric)).status_code == 403
        ctx.permissions = {EVALUATION_MANAGE}
        rid = (await client.post(rubrics, json=rubric)).json()["id"]
        path = base + "/calibration-runs"
        gold = {"a": "PASS", "b": "REJECT", "dev": "PASS"}
        payload = {
            "profile_id": str(draft.profile_id),
            "scorer_id": "judge",
            "model": "fake",
            "prompt_version": "p1",
            "language": "en",
            "rubric_version_id": rid,
            "samples": [
                {
                    "key": k,
                    "prompt": k,
                    "answer": "sample",
                    "split": "DEV" if k == "dev" else "HOLDOUT",
                    "prediction": "REJECT" if k == "dev" else "PASS" if bad else v,
                }
                for k, v in gold.items()
            ],
        }
        assert (
            await client.post(path, json={**payload, "samples": payload["samples"] * 2})
        ).status_code == 422
        # The request context still grants management after a database downgrade.
        session.db.get(WorkspaceMembership, (ws, owner)).role = WorkspaceRole.VIEWER
        await session.commit()
        denied = await client.post(path, json=payload)
        assert denied.status_code == 403 and denied.json() == {"code": "FORBIDDEN"}
        assert await session.scalar(select(JudgeCalibrationRun.id)) is None
        session.db.get(WorkspaceMembership, (ws, owner)).role = WorkspaceRole.DEVELOPER
        await session.commit()
        created = await client.post(path, json=payload)
        assert created.status_code == 201
        run = created.json()
        url = path + "/" + run["id"]
        other = str(uuid4())
        assert (await client.get(url.replace(str(ws), other))).status_code == 403
        ctx.workspace_id = other
        assert (await client.get(url.replace(str(ws), other))).status_code == 404
        ctx.workspace_id = str(ws)

        async def post(actor, action, labels):
            ctx.user_id = str(actor)
            return await client.post(url + "/" + action, json={"labels": labels})

        assert (await post(owner, "reviews", gold)).status_code == 409
        assert (await post(one, "reviews", {})).status_code == 422
        assert (await post(one, "reviews", gold)).status_code == 201
        assert (await post(one, "reviews", gold)).status_code == 409
        assert (await post(third, "adjudicate", {})).status_code == 409
        ctx.user_id = str(two)
        blind = (await client.get(url)).json()
        assert "prediction" not in str(blind) and str(one) not in str(blind)
        assert "reviews" not in blind and "split" not in blind["samples"][0]
        assert (await post(two, "reviews", {**gold, "b": "PASS"})).status_code == 201
        assert (await post(two, "adjudicate", {"b": "REJECT"})).status_code == 409
        assert (await post(owner, "adjudicate", {"b": "REJECT"})).status_code == 409
        assert (await post(third, "adjudicate", {})).status_code == 422
        assert (await client.get(url)).json()["conflicts"] == ["b"]

        run_id = UUID(run["id"])
        with pytest.raises(AgentHubError):
            await CalibrationService(session).adjudicate(workspace_id=ws, run_id=run_id, metrics={})
        result = (await post(third, "adjudicate", {"b": "REJECT"})).json()
        assert (await post(third, "adjudicate", {"b": "REJECT"})).status_code == 409
        binding = {"judge": {"report_id": run["id"], "report_hash": result["report_hash"]}}
        if bad:
            assert result["status"] == "REJECTED"
            with pytest.raises(AgentHubError):
                await publish(binding)
            return
        assert result["status"] == "CALIBRATED" and result["metrics"]["accuracy"] == 1
        scorer["id"] = "other"
        with pytest.raises(AgentHubError, match="calibrated"):
            await publish({"other": binding["judge"]})
        scorer["id"] = "judge"
        with pytest.raises(AgentHubError):
            await publish({"judge": {**binding["judge"], "report_hash": "0" * 64}})
        version = await publish(binding)
        row = session.db.get(JudgeCalibrationRun, run_id)
        row.next_check_at = datetime.now(UTC) - timedelta(days=1)
        await session.commit()
        assert (await client.get(path + "/due")).json() == [run["id"]]
        with pytest.raises(AgentHubError):
            await require_calibrated_scorers(session, version)
        assert (await post(owner, "drift-checks", gold)).status_code == 422

        async def predict(config, rubric, items):
            assert config["model"] == "fake" and rubric["version"] == "v1"
            assert [i["key"] for i in items] == ["a", "b"]
            assert all("prediction" not in i and "gold" not in i for i in items)
            return {"a": "PASS", "b": "REJECT"}

        monitor = ReviewService(session, ws)
        assert (await monitor.monitor_due(run_id, owner, predict)).status == "CALIBRATED"
        await session.commit()
        assert await monitor.monitor_due(run_id, owner, predict) is None
        await require_calibrated_scorers(session, version)
        drift = (await post(owner, "drift-checks", {"a": "PASS", "b": "PASS"})).json()
        assert drift["status"] == "REJECTED" and drift["report_hash"] == result["report_hash"]
        with pytest.raises(AgentHubError):
            await require_calibrated_scorers(session, version)
