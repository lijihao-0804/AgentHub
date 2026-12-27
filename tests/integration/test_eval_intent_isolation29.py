"""Exercise real membership changes and DEV discovery with synthetic workspaces."""

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import update

from apps.api import evaluation_assistant as planner
from apps.api.app import create_app
from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.core.config.settings import Settings
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval_profile_catalog import db_factory, migrated_database, pytestmark
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _item, _manager_context

__all__ = ["db_factory", "migrated_database", "pytestmark"]


async def _workspace(session):
    base = await _seed(session, label=uuid4().hex)
    base["profile"].capabilities = {"max_context_tokens": 8192}
    service = EvaluationDatasetService()
    context = _manager_context(base)
    dataset = await service.create_dataset(session, context=context, name="dev-" + uuid4().hex)
    version = await service.create_version(
        session,
        context=context,
        dataset_id=dataset.id,
        items=[
            _item("hidden-dev", split="DEV", ordinal=0, category="KNOWLEDGE_QA"),
            _item("hidden-holdout", split="HOLDOUT", ordinal=1, category="TOOL"),
        ],
    )
    await service.publish_version(
        session, context=context, dataset_id=dataset.id, version_id=version.id
    )
    return SimpleNamespace(
        org=base["organization_id"],
        ws=base["workspace_id"],
        user=base["user"].id,
        model=str(base["profile"].id),
        name=dataset.name,
        version=str(version.id),
        url=f"/api/v1/workspaces/{base['workspace_id']}/evaluation/intent-plan",
    )


async def test_same_goal_distinct_workspace_and_membership_at_readback(db_factory, monkeypatch):
    async with db_factory() as session:
        a, b = await _workspace(session), await _workspace(session)
        session.add(OrganizationMembership(organization_id=a.org, user_id=b.user, role="MEMBER"))
        await session.commit()

    settings = Settings(testing=True, run_execution_in_worker=False)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    goal = "Check citation accuracy"
    sends = []
    downgrade = False

    async def generate(ctx, plan, request, *, before_provider_attempt):
        await before_provider_attempt()
        sends.append((ctx.workspace_id, str(plan.primary.id), request))
        if downgrade:
            async with db_factory() as session:
                await session.execute(
                    update(WorkspaceMembership)
                    .where(
                        WorkspaceMembership.workspace_id == a.ws,
                        WorkspaceMembership.user_id == b.user,
                    )
                    .values(role="VIEWER")
                )
                await session.commit()
        return ModelResponse("RESEARCH_QA", "fake", "fixture", usage=ModelUsage(11, 2, 13))

    async def generator(_):
        return SimpleNamespace(generate_resolved=generate)

    monkeypatch.setattr(planner, "get_citation_qa_generator", generator)

    def payload(model):
        return {"goal": goal, "model_profile_id": model, "model_consent": True}

    async with _client(app, a.user, settings) as ca, _client(app, b.user, settings) as cb:
        # Organization membership alone gives B no access to A's workspace.
        denied = await cb.post(a.url, json=payload(a.model))
        assert denied.status_code == 404 and a.name not in denied.text
        for model in (b.model, str(uuid4())):
            unavailable = await ca.post(a.url, json=payload(model))
            assert unavailable.status_code == 422
            assert unavailable.json()["error"]["code"] == "EVALUATION_PLANNER_MODEL_UNAVAILABLE"
            assert model not in unavailable.text
        assert not sends
        for client, own, other in ((ca, a, b), (cb, b, a)):
            response = await client.post(own.url, json=payload(own.model))
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            [row] = response.json()["matches"]["datasets"]
            assert row["id"] == own.version and row["name"] == own.name
            assert set(row) == {"id", "dataset_id", "version", "name"}
            assert not any(
                value in response.text
                for value in (
                    other.name,
                    other.version,
                    goal,
                    "hidden-dev",
                    "hidden-holdout",
                )
            )
            ws, profile, request = sends[-1]
            assert (ws, profile) == (str(own.ws), own.model)
            assert len(request.messages) == 2 and request.messages[-1].content == goal
            assert not request.tools and not any(
                value in repr(request.messages)
                for value in (
                    own.name,
                    other.name,
                    own.version,
                    other.version,
                    str(own.user),
                    str(other.user),
                    "hidden-dev",
                    "hidden-holdout",
                )
            )

        async with db_factory() as session:
            session.add(
                WorkspaceMembership(
                    workspace_id=a.ws,
                    organization_id=a.org,
                    user_id=b.user,
                    role="DEVELOPER",
                )
            )
            await session.commit()
        downgrade = True
        # B starts as developer in A, becomes viewer while the model is working.
        for _ in range(2):
            refused = await cb.post(a.url, json=payload(a.model))
            assert refused.status_code == 403
            assert not any(
                value in refused.text for value in (a.version, a.name, "meter", "RESEARCH_QA")
            )
        assert [(ws, profile) for ws, profile, _ in sends] == [
            (str(a.ws), a.model),
            (str(b.ws), b.model),
            (str(a.ws), a.model),
        ]
