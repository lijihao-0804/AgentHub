"""IC-01: experiment finalize freezes policy/profile/env/budget; run copies binding."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentVersion
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.env_registry import EnvironmentRegistryService
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.evaluation.service import EvaluationDatasetService
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _item, _manager_context, _pricing

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_experiment_runtime_binding_frozen_and_copied(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"ic01-{uuid4().hex}")
        context = _manager_context(base)
        ws, user = base["workspace_id"], base["user"].id
        dataset = await EvaluationDatasetService().create_dataset(
            session, context=context, name=f"ic01-{uuid4().hex}"
        )
        version = await EvaluationDatasetService().create_version(
            session, context=context, dataset_id=dataset.id,
            items=[_item("a", split="DEV", ordinal=0, category="TOOL")],
        )
        await EvaluationDatasetService().publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        policy_service = EvaluationPolicyService(session)
        policy_version = await policy_service.create_draft(
            workspace_id=ws, created_by=user, name=f"p-{uuid4().hex}", mode="READ_ONLY"
        )
        await policy_service.publish(workspace_id=ws, version_id=policy_version.id)
        profile_service = EvaluationProfileService(session)
        profile_version = await profile_service.create_draft(
            workspace_id=ws, created_by=user, name=f"prof-{uuid4().hex}",
            config=get_template("TOOL_CALL"),
        )
        await profile_service.publish(workspace_id=ws, version_id=profile_version.id)
        env_service = EnvironmentRegistryService(session)
        env = await env_service.register(
            workspace_id=ws, created_by=user, name=f"env-{uuid4().hex}",
            kind="SUPPORT_FIXTURE", version="v1",
        )
        await env_service.publish(workspace_id=ws, profile_id=env.id)
        await session.commit()

        experiment_service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
        experiment = await experiment_service.create_experiment(
            session, context=context, name=f"exp-{uuid4().hex}", description=None,
            dataset_version_id=version.id, split="DEV", purpose="DEVELOPMENT",
            execution_policy_version_id=policy_version.id,
            profile_version_id=profile_version.id,
            environment_profile_version_id=env.id,
            budget_policy={"max_cost_usd": "1.00"},
        )
        pricing = await _pricing(session, base)
        before = base["version"]
        candidate_spec = {
            **before.resolved_spec,
            "prompt": {**before.resolved_spec["prompt"], "prompt_version": 2},
        }
        candidate = AgentVersion(
            workspace_id=before.workspace_id,
            agent_id=before.agent_id,
            version_number=before.version_number + 1,
            spec_schema_version=before.spec_schema_version,
            resolved_spec=candidate_spec,
            resolved_spec_hash=canonical_json_hash(candidate_spec),
            created_by=before.created_by,
        )
        session.add(candidate)
        await session.flush()
        await experiment_service.add_variant(
            session, context=context, experiment_id=experiment.id, label="baseline",
            agent_version_id=before.id, pricing_snapshot_id=pricing.id, ordinal=0,
        )
        await experiment_service.add_variant(
            session, context=context, experiment_id=experiment.id, label="candidate",
            agent_version_id=candidate.id, pricing_snapshot_id=pricing.id, ordinal=1,
        )
        finalized = await experiment_service.finalize_experiment(
            session, context=context, experiment_id=experiment.id
        )
        runtime = finalized.spec_json["runtime"]
        assert runtime["execution_policy"]["version_id"] == str(policy_version.id)
        assert runtime["profile"]["version_id"] == str(profile_version.id)
        assert runtime["environment"]["version_id"] == str(env.id)
        assert runtime["budget_policy_hash"]

        run, _ = await experiment_service.create_run(
            session, context=context, experiment_id=experiment.id
        )
        assert run.execution_policy_version_id == policy_version.id
        assert run.profile_version_id == profile_version.id
        assert run.environment_profile_version_id == env.id
        assert run.budget_policy == {"max_cost_usd": "1.00"}
