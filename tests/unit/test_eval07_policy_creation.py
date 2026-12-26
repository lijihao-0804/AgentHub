from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationDatasetVersionStatus


async def _create(session, policy, *, holdout=False, legacy=False):
    context = SimpleNamespace(
        permissions={EVALUATION_MANAGE}, workspace_id=str(uuid4()), user_id=str(uuid4())
    )
    build = Mock()
    build.get_build_sha.return_value = "a" * 40
    return await ExperimentService(build).create_experiment(
        session,
        context=context,
        name="policy validation",
        description=None,
        dataset_version_id=uuid4(),
        split="HOLDOUT" if holdout else "DEV",
        purpose="HOLDOUT_VALIDATION" if holdout else "DEVELOPMENT",
        budget_policy=policy,
        legacy_mode=legacy,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ([], "Invalid evaluation budget policy"),
        ({"max_concurrency": True}, "max_concurrency"),
        ({"max_concurrency": 33}, "max_concurrency"),
        ({"case_timeout_seconds": "NaN"}, "case_timeout_seconds"),
        ({"max_wall_seconds": -1}, "max_wall_seconds"),
        ({"max_cost_amount": "Infinity"}, "max_cost_amount"),
        ({"max_tokens": 1.5}, "max_tokens"),
    ],
)
async def test_invalid_policy_rejected_before_default_policy_or_database_access(policy, message):
    session = Mock(spec=AsyncSession)
    with pytest.raises(AgentHubError, match=message) as error:
        await _create(session, policy)
    assert error.value.code == "EVALUATION_BUDGET_POLICY_INVALID"
    assert error.value.status_code == 422
    assert not session.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "code"),
    [
        (["invalid"], "EVALUATION_BUDGET_POLICY_INVALID"),
        ({"holdout_max_exposures": 1, "max_tokens": -1}, "EVALUATION_BUDGET_POLICY_INVALID"),
        ({"max_tokens": 0}, "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED"),
    ],
)
async def test_legacy_holdout_checks_both_policy_requirements(policy, code):
    session = Mock(spec=AsyncSession)
    with pytest.raises(AgentHubError) as error:
        await _create(session, policy, holdout=True, legacy=True)
    assert error.value.code == code
    assert error.value.status_code == 422
    assert not session.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy",
    [
        None,
        {},
        {
            "max_concurrency": 32,
            "case_timeout_seconds": "2.5",
            "max_wall_seconds": 0,
            "max_cost_amount": "0.0100",
            "max_tokens": 0,
            "holdout_max_exposures": 1,
        },
    ],
)
async def test_creation_preserves_valid_policy_without_materializing_runner_defaults(policy):
    session = Mock(spec=AsyncSession)
    dataset = SimpleNamespace(
        id=uuid4(),
        status=EvaluationDatasetVersionStatus.PUBLISHED,
        content_hash="b" * 64,
        schema_version=1,
    )
    session.scalar.side_effect = [dataset, 1, False, False, None, False]
    experiment = await _create(session, policy, holdout=bool(policy), legacy=True)
    assert experiment.budget_policy == (policy or {})
    session.add.assert_called_once_with(experiment)
    session.commit.assert_awaited_once()
