"""One goal, one selected profile, one attempt; data never enters the model."""

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select

from apps.api import evaluation_assistant as planner
from apps.api.app import create_app
from packages.core.config.settings import Settings
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentHoldoutExposure
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from packages.model_gateway.errors import EmptyModelResponseError
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval_profile_catalog import db_factory, migrated_database, pytestmark
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _item, _manager_context

__all__ = ["db_factory", "migrated_database", "pytestmark"]


async def test_dev_only_plan_never_executes_or_ships_cases(db_factory, monkeypatch):
    settings = Settings(testing=True, run_execution_in_worker=False)
    service = EvaluationDatasetService()
    async with db_factory() as session:
        other = await _seed(session, label=uuid4().hex)
        base = await _seed(session, label=uuid4().hex)
        base["profile"].capabilities = {"max_context_tokens": 8192, "tool_calling": True}
        context = _manager_context(base)
        ws, user, foreign, model = (
            base["workspace_id"],
            base["user"].id,
            other["workspace_id"],
            base["profile"].id,
        )
        foreign_model_id = str(other["profile"].id)
        ds = await service.create_dataset(
            session, context=context, name="synthetic-dev-" + uuid4().hex
        )
        items = [
            _item("secret-dev-case", split="DEV", ordinal=0, category="KNOWLEDGE_QA"),
            _item("secret-hidden-case", split="HOLDOUT", ordinal=1, category="TOOL"),
        ]
        version = await service.create_version(
            session, context=context, dataset_id=ds.id, items=items
        )
        await service.publish_version(
            session, context=context, dataset_id=ds.id, version_id=version.id
        )
        version_id = str(version.id)
        name = ds.name
        await session.commit()

    async def totals():
        async with db_factory() as session:
            return [
                await session.scalar(
                    select(func.count()).select_from(t).where(t.workspace_id == ws)
                )
                for t in (EvaluationExperiment, EvaluationExperimentHoldoutExposure)
            ]

    counters = await totals()
    goal = "Can we check citations in research answers?"
    calls = []
    outcome = "ok"

    async def generate(ctx, plan, req, *, before_provider_attempt):
        await before_provider_attempt()
        calls.append(req)
        assert ctx.workspace_id == str(ws)
        assert plan.primary.id == model and plan.primary.max_tokens == 64
        assert not plan.fallbacks and plan.retry_policy.max_attempts == 1
        assert len(req.messages) == 2 and req.messages[-1].content == goal
        assert all(
            t not in repr(req.messages)
            for t in [name, version_id, str(user), "secret-dev-case", "secret-hidden-case"]
        )
        if outcome == "timeout":
            raise ModelAttemptBudgetError("UNKNOWN_OUTCOME", "private dispatch details")
        answer = ModelResponse(
            content="" if outcome == "empty" else "RESEARCH_QA",
            provider="fake",
            model="test",
            usage=ModelUsage(80, 5, 85),
        )
        if outcome == "empty":
            raise EmptyModelResponseError(output_limit_reached=True, response=answer)
        return answer

    async def generator(_):
        return SimpleNamespace(generate_resolved=generate)

    monkeypatch.setattr(planner, "get_citation_qa_generator", generator)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    url = f"/api/v1/workspaces/{ws}/evaluation/intent-plan"
    async with _client(app, user, settings) as client:
        assert (
            await client.post(url.replace(str(ws), str(foreign)), json={"goal": goal})
        ).status_code == 404
        for bad in (
            {"goal": goal, "split": "HOLDOUT"},
            {"goal": goal, "model_profile_id": str(model)},
            {"goal": "private@example.test", "model_profile_id": str(model), "model_consent": True},
        ):
            denied = await client.post(url, json=bad)
            assert denied.status_code == 422 and "private@example.test" not in denied.text
        wrong = await client.post(
            url, json={"goal": goal, "model_profile_id": foreign_model_id, "model_consent": True}
        )
        assert wrong.status_code == 422 and foreign_model_id not in wrong.text
        tool = await client.post(url, json={"choice": "TOOL_CALL"})
        assert tool.status_code == 200, tool.text
        assert tool.json()["status"] == "OK" and tool.json()["meter"] is None
        assert tool.json()["matches"]["datasets"] == []
        manual = await client.post(url, json={"goal": goal})
        assert manual.status_code == 200 and manual.json()["task"] == "RESEARCH_QA"
        assert manual.json()["status"] == "OK" and manual.json()["meter"] is None
        assert not calls
        payload = {"goal": goal, "model_profile_id": str(model), "model_consent": True}
        rendered = await client.post(url, json=payload)
        assert rendered.status_code == 200, rendered.text
        row = rendered.json()
        assert row["source"] == "model" and row["matches"] == manual.json()["matches"]
        assert row["status"] == "OK" and row["meter"]["input_tokens"] == 80
        assert row["recipe"]["key"] == "RESEARCH_QA"
        assert [r["id"] for r in row["matches"]["datasets"]] == [version_id]
        assert "no-store" in rendered.headers["cache-control"]
        assert not any(v in rendered.text for v in ("secret-dev-case", "secret-hidden-case", goal))
        assert len(calls) == 1
        outcome = "empty"
        empty = await client.post(url, json=payload)
        assert empty.status_code == 200
        body = empty.json()
        assert body["status"] == "EMPTY_RESPONSE" and body["task"] == "CLARIFY"
        assert body["meter"] == row["meter"] and body["matches"] is body["recipe"] is None
        assert len(calls) == 2
        outcome = "timeout"
        unknown = await client.post(url, json=payload)
        assert unknown.status_code == 409
        assert unknown.json()["error"]["code"] == "UNKNOWN_OUTCOME"
        assert "private dispatch details" not in unknown.text
    assert len(calls) == 3
    assert await totals() == counters == [0, 0]
