"""Generated business rows only. No database connection, provider or real holdout."""

import asyncio
from contextlib import nullcontext
from contextvars import copy_context
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environments import ENVIRONMENTS, business, trial_release
from packages.evaluation.experiments import ExperimentService, _freeze_interactive
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.interactive_lifecycle import (
    INTERACTIVE_SIMULATOR_VERSION,
    CaseExecutionIdentity,
    InteractiveLifecycle,
)
from packages.evaluation.interactive_protocol import interactive_protocol_manifest
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentRun
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.tool_trial_budget import PRICED_MODEL, admit_mixed_trial
from scripts.eval41_education_cases import education_cases
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import trial_item
from tests.unit.test_tool_trial_budget import _proof

pytestmark = pytest.mark.asyncio
DIGEST = canonical_json_hash("synthetic-release")


@pytest.fixture
def inputs():
    return [
        trial_item(cases()[0])["input"] for cases in (refund_cases, education_cases, research_cases)
    ]


async def _freeze(inputs, *, session=None, purpose="HOLDOUT_VALIDATION"):
    manifest = {}
    await _freeze_interactive(
        session,
        manifest,
        inputs,
        workspace_id=uuid4(),
        purpose=purpose,
        budget_policy={},
        profile=None,
        pricing_id=None,
        seed=None,
        max_turns=None,
    )
    return manifest


async def test_exact_publication_is_task_local_single_use_and_preserves_manifest(inputs):
    with pytest.raises(AgentHubError):
        ExperimentService._validate_definition("DEV", "HOLDOUT_VALIDATION", 1)
    with pytest.raises(AgentHubError):
        await _freeze(inputs)
    with trial_release.authorize_publication(inputs, manifest_hash=DIGEST):
        with pytest.raises(ValueError):
            with trial_release.authorize_publication(inputs, manifest_hash=DIGEST):
                pytest.fail("nested authority")
        with pytest.raises(AgentHubError):
            await asyncio.create_task(_freeze(inputs))
        with pytest.raises(AgentHubError):
            await _freeze(inputs, purpose="RELEASE_GATE")
        assert await _freeze(inputs[::-1]) == await _freeze(inputs, purpose="DEVELOPMENT")
        with pytest.raises(AgentHubError):
            await _freeze(inputs)
    with trial_release.authorize_publication(inputs, manifest_hash=DIGEST):
        captured = copy_context()
    with pytest.raises(AgentHubError):
        captured.run(trial_release.consume_publication, None, inputs)


@pytest.mark.parametrize("digest", [None, 1, "a" * 63, "f" * 65, "A" * 64, "g" * 64, DIGEST + "\n"])
async def test_invalid_manifest_hash(inputs, digest):
    with pytest.raises(ValueError):
        with trial_release.authorize_publication(inputs, manifest_hash=digest):
            pytest.fail("invalid digest")


@pytest.mark.parametrize("change", ["missing", "duplicate", "extra", "changed", "support", "empty"])
async def test_input_drift_consumes_attempt_without_freezing(inputs, change):
    altered = deepcopy(inputs)
    if change == "missing":
        altered.pop()
    elif change == "duplicate":
        altered.append(altered[0])
    elif change == "extra":
        altered.append(dict(altered[0], task="another synthetic task"))
    elif change == "support":
        altered = [{"environment_ref": "support_customer", "simulator": {}}]
    elif change == "empty":
        altered = []
    else:
        altered[1]["simulator"]["scripted_messages"][0] = "different"
    with trial_release.authorize_publication(inputs, manifest_hash=DIGEST):
        for rows in (altered, inputs):
            with pytest.raises(AgentHubError) as denied:
                await _freeze(rows)
            assert denied.value.code == "INTERACTIVE_ENVIRONMENT_INVALID"


@pytest.mark.parametrize("change", ["dynamic", "short", "flag", "ticket", "unknown", "duplicate"])
async def test_operator_cannot_extend_the_closed_protocol(inputs, change):
    data = inputs[0]
    if change == "dynamic":
        data["simulator"]["mode"] = "dynamic"
    elif change == "short":
        data["max_turns"] = data["simulator"]["max_turns"] = 4
    elif change == "flag":
        data["release_hash"] = DIGEST
    elif change == "ticket":
        data["seed_open_ticket"] = True
    elif change == "unknown":
        data["environment_ref"] = "ops_service"
    else:
        inputs.append(deepcopy(data))
    with pytest.raises(ValueError):
        with trial_release.authorize_publication(inputs, manifest_hash=DIGEST):
            pytest.fail("invalid business protocol")


def _arms():
    return [{"variant_metadata": {"method_hash": DIGEST}} for _ in range(2)]


@pytest.mark.parametrize(
    "fault", [None, "mixed", "wrong_arm", "missing_arm", "incomplete", "reuse"]
)
async def test_publication_guard_on_native_session_is_removed_at_exit(inputs, fault):
    async with AsyncSession(expire_on_commit=False) as work:
        # Drive the session-local event without connecting to a database.
        sync = work.sync_session
        sync.scalar = MagicMock(return_value=len(inputs) + (fault == "mixed"))
        experiment = EvaluationExperiment(
            id=uuid4(),
            purpose="HOLDOUT_VALIDATION",
            split="HOLDOUT",
            spec_json={"variants": _arms()},
        )
        before = tuple(sync.dispatch.before_flush)
        with (
            pytest.raises(PermissionError, match="TRIAL_RELEASE_") if fault else nullcontext(),
            trial_release.authorize_publication(inputs, manifest_hash=DIGEST),
        ):
            await _freeze(inputs, session=work)
            sync.add(experiment)
            if fault == "mixed":
                await work.flush()  # Must stop in the actual hook before accessing a connection.
            sync.dispatch.before_flush(sync, None, None)
            sync.expunge(experiment)
            if fault == "wrong_arm":
                experiment.spec_json["variants"][1]["variant_metadata"]["method_hash"] = "0" * 64
            if fault == "missing_arm":
                experiment.spec_json["variants"].pop()
            if fault != "incomplete":
                sync.add(
                    EvaluationExperimentRun(
                        experiment_id=experiment.id,
                        purpose=experiment.purpose,
                        split=experiment.split,
                    )
                )
                sync.dispatch.before_flush(sync, None, None)
                if fault == "reuse":
                    sync.dispatch.before_flush(sync, None, None)
        assert tuple(sync.dispatch.before_flush) == before


@pytest.fixture
def runtime(inputs):
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "local", 1)
    ids = [identity.item_id, uuid4(), uuid4()]
    hashes = tuple(map(canonical_json_hash, inputs))
    refs = frozenset(row["environment_ref"] for row in inputs)
    budget = admit_mixed_trial(
        refs,
        model=PRICED_MODEL,
        requests_per_turn=1,
        pairs=len(inputs) * 3,
        max_output_tokens=512,
        attestation=_proof(max_billable_output_tokens=512, max_attempts_per_episode=5),
    )
    run = NS(
        workspace_id=identity.workspace_id,
        id=identity.run_id,
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        created_by=uuid4(),
        execution_policy_version_id=uuid4(),
        purpose="HOLDOUT_VALIDATION",
        split="HOLDOUT",
        repetitions=3,
    )
    binding = business.TrialBinding(
        Path.cwd() / "unused",
        run.workspace_id,
        run.experiment_id,
        run.id,
        budget,
        frozenset(hashes),
        frozenset({identity.variant_id, uuid4()}),
        repetitions=3,
        adapter=object(),
        release_hash=DIGEST,
        items=tuple(zip(ids, hashes, strict=True)),
    )
    case = NS(
        id=identity.case_id,
        workspace_id=run.workspace_id,
        dataset_item_id=identity.item_id,
        experiment_variant_id=identity.variant_id,
        repetition_index=0,
        lease_owner=identity.owner,
        lease_generation=identity.generation,
    )
    item = NS(
        id=identity.item_id,
        category="INTERACTIVE",
        split=run.split,
        dataset_version_id=run.dataset_version_id,
        input=inputs[0],
        expected=trial_item(refund_cases()[0])["expected"],
    )
    manifest = {
        "interactive": interactive_protocol_manifest(),
        "interactive_environments": {ref: ENVIRONMENTS.binding(ref) for ref in refs},
    }
    return NS(identity=identity, run=run, binding=binding, case=case, item=item, manifest=manifest)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "purpose",
        "split",
        "item",
        "wrong_arm",
        "arm_id",
        "missing",
        "unbound",
        "refs",
        "repeat",
    ],
)
async def test_lifecycle_requires_bound_pair_and_exact_item(runtime, fault):
    r = runtime
    session = AsyncMock()
    session.scalar.side_effect = [r.item, r.manifest]
    variants = [(arm, {"method_hash": DIGEST}) for arm in r.binding.variants]
    if fault == "purpose":
        r.run.purpose = "RELEASE_GATE"
    if fault == "split":
        r.run.split = "DEV"
    if fault == "item":
        r.item.split = "DEV"
    if fault == "refs":
        del r.manifest["interactive_environments"][business.EDUCATION]
    if fault == "repeat":
        r.run.repetitions = 1
    if fault == "wrong_arm":
        variants[1][1]["method_hash"] = "0" * 64
    if fault == "arm_id":
        variants[1] = (uuid4(), variants[1][1])
    if fault == "missing":
        variants.pop()
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = variants
    check = InteractiveLifecycle(MagicMock())._validate_frozen_item_hashes(
        session,
        case=r.case,
        run=r.run,
        fixture_ref=r.item.input["environment_ref"],
        seed=0,
        input_hash=canonical_json_hash(r.item.input),
        policy_hash=canonical_json_hash({}),
    )
    if fault == "unbound":
        with pytest.raises(AgentHubError):
            await check
        return
    with business.bind_trial(r.binding):
        if fault:
            with pytest.raises(AgentHubError) as denied:
                await check
            assert denied.value.code == "INTERACTIVE_EPISODE_CONFIGURATION_CONFLICT"
        else:
            assert await check == INTERACTIVE_SIMULATOR_VERSION
            session.execute.assert_awaited_once()


@pytest.mark.parametrize("fault", [None, "arm", "variant", "sandbox", "permission"])
async def test_prepare_checks_release_before_episode_or_fixture(runtime, fault, monkeypatch):
    r = runtime
    context = NS(
        workspace_id=r.run.workspace_id,
        user_id=r.run.created_by,
        execution_origin="EVALUATION",
        permissions=set() if fault == "permission" else {"evaluation_run"},
    )
    policy = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
    policy_id = r.run.execution_policy_version_id
    frozen = {
        "version_id": str(policy_id),
        "mode": "SANDBOX",
        "policy_hash": policy_version_hash(policy),
    }
    spec = {"runtime": {"execution_policy": frozen}, "variants": _arms()}
    variant = NS(id=r.identity.variant_id, variant_metadata={"method_hash": DIGEST})
    if fault == "arm":
        spec["variants"][1]["variant_metadata"].clear()
    if fault == "variant":
        variant.variant_metadata.clear()
    if fault == "sandbox":
        frozen["mode"] = "READ_ONLY"
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(side_effect=[r.manifest, spec])
    driver = InteractiveScenarioDriver(
        NS(runtime=NS(session_factory=factory)),
        context_factory=AsyncMock(return_value=context),
        environment_factory=lambda ctx, item: ENVIRONMENTS.create(
            factory,
            workspace_id=ctx.workspace_id,
            environment_ref=item.input["environment_ref"],
            sandbox_workspace_ids={ctx.workspace_id},
        ),
    )
    reserve = AsyncMock(side_effect=PermissionError("TEST_STOP_BEFORE_STORAGE"))
    monkeypatch.setattr(InteractiveLifecycle, "reserve", reserve)
    monkeypatch.setattr(InteractiveLifecycle, "terminate", AsyncMock())
    monkeypatch.setattr(InteractiveLifecycle, "cleanup", AsyncMock())
    with business.bind_trial(r.binding):
        with pytest.raises((PermissionError, AgentHubError)) as denied:
            await driver.prepare(run=r.run, variant=variant, item=r.item, case_identity=r.identity)
    if not fault:
        reserve.assert_awaited_once()
        assert str(denied.value) == "TEST_STOP_BEFORE_STORAGE"
        return
    reserve.assert_not_awaited()
    if fault == "permission":
        assert denied.value.code == "FORBIDDEN"
    else:
        assert str(denied.value) == (
            "TRIAL_POLICY_REQUIRED" if fault == "sandbox" else "TRIAL_RELEASE_BINDING_INVALID"
        )
