"""Budget admission must follow the experiment writer's frozen support protocol."""

from uuid import UUID

import pytest

from packages.evaluation.case_budget_admission import (
    CaseBudgetAdmissionReason,
    InteractiveCaseBudgetCandidate,
)
from packages.evaluation.experiments import _freeze_interactive
from packages.evaluation.reproducibility import default_evaluator_manifest
from tests.unit.test_case_budget_admission import _assert_refused, _input_contract, _validate


async def _support_manifest():
    manifest = default_evaluator_manifest()
    await _freeze_interactive(
        None,
        manifest,
        [_input_contract()],
        workspace_id=UUID(int=1),
        purpose="RELEASE_GATE",
        budget_policy={"holdout_max_exposures": 10},
        profile=None,
        pricing_id=None,
        seed=None,
        max_turns=None,
    )
    return manifest


@pytest.mark.asyncio
async def test_frozen_support_manifest_reaches_budget_candidate():
    manifest = await _support_manifest()
    assert "interactive_environments" in manifest
    assert isinstance(_validate(evaluator_manifest=manifest), InteractiveCaseBudgetCandidate)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["null", "empty", "extra", "kind", "version", "field"])
async def test_explicit_environment_must_match_frozen_support_exactly(fault):
    manifest = await _support_manifest()
    bindings = manifest["interactive_environments"]
    if fault == "null":
        manifest["interactive_environments"] = None
    elif fault == "empty":
        bindings.clear()
    elif fault == "extra":
        bindings["other"] = dict(bindings["support_customer"])
    else:
        bindings["support_customer"][fault] = "unknown"
    _assert_refused(
        _validate(evaluator_manifest=manifest), CaseBudgetAdmissionReason.MANIFEST_UNKNOWN
    )


@pytest.mark.asyncio
async def test_environment_binding_does_not_authorize_other_manifest_changes():
    manifest = await _support_manifest()
    _assert_refused(
        _validate(evaluator_manifest={**manifest, "legacy_runtime_semantics": True}),
        CaseBudgetAdmissionReason.MANIFEST_UNKNOWN,
    )
    manifest["evaluator_versions"]["interactive-evaluator"] = "unknown"
    _assert_refused(
        _validate(evaluator_manifest=manifest),
        CaseBudgetAdmissionReason.MANIFEST_VERSION_UNSUPPORTED,
    )
