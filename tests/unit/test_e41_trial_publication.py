"""Synthetic evidence trials must retain their domain and private grading contract."""

from copy import deepcopy
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_admission import CaseBudgetAdmissionReason
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.experiments import _freeze_interactive
from scripts import eval41_experiment as trial
from scripts.eval41_education_cases import education_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import trial_item
from tests.unit.test_case_budget_admission import (
    _assert_refused,
    _input_contract,
    _manifest,
    _validate,
)
from tests.unit.test_e41_experiment import publication as publication

DOMAINS = {"education_synthetic": education_cases, "research_synthetic": research_cases}
BINDING = {"kind": "business_fixture", "version": "transaction-v1"}


@pytest.fixture(params=DOMAINS)
def ref(request):
    return request.param


def _contains_grading_key(value):
    if isinstance(value, dict):
        return bool({"answers", "evidence"} & value.keys()) or any(
            map(_contains_grading_key, value.values())
        )
    return isinstance(value, list) and any(map(_contains_grading_key, value))


def test_registry_resolves_exact_domain_inside_sandbox(ref):
    workspace = uuid4()
    assert ENVIRONMENTS.supports(ref)
    assert ENVIRONMENTS.binding(ref) == BINDING
    env = ENVIRONMENTS.create(
        None, workspace_id=workspace, environment_ref=ref, sandbox_workspace_ids={workspace}
    )
    assert env.ref == ref


def test_all_turns_keep_answers_in_grading_only(ref):
    cases = DOMAINS[ref]()
    assert cases
    for case in cases:
        row = trial_item(deepcopy(case))
        assert row["input"]["environment_ref"] == ref
        assertions = row["expected"]["assertions"]
        assert isinstance(assertions["answers"], list)
        assert len(assertions["answers"]) == len(assertions["evidence"]) == 5
        for turn, answers, evidence in zip(
            case["turns"], assertions["answers"], assertions["evidence"], strict=True
        ):
            assert answers == turn["answers"] and evidence == turn["evidence"]
            assert isinstance(answers, list) and 1 <= len(answers) <= 8
            assert all(isinstance(a, str) and 1 <= len(a) <= 40 for a in answers)
            if {"缺证", "无提问"}.intersection(answers):
                assert len(answers) == 1
        assert not _contains_grading_key({k: v for k, v in row.items() if k != "expected"})
        assert set(row["expected"]) == {"assertions"}
        assert trial._trial_items([row]) == [row]


@pytest.mark.parametrize("field", ["answers", "evidence"])
def test_compiler_requires_both_grading_fields_on_each_turn(ref, field):
    case = deepcopy(DOMAINS[ref]()[0])
    del case["turns"][2][field]
    with pytest.raises(ValueError):
        trial_item(case)


@pytest.mark.parametrize("invalid", [[], [""], ["字" * 41], list("123456789"), [1], "缺证"])
def test_compiler_rejects_invalid_answer_choices(ref, invalid):
    case = deepcopy(DOMAINS[ref]()[0])
    case["turns"][2]["answers"] = invalid
    with pytest.raises(ValueError):
        trial_item(case)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["answers", "evidence"])
@pytest.mark.parametrize("change", ["missing", "short", "leaked"])
async def test_grading_drift_stops_before_publication(ref, field, change, publication):
    row = trial_item(DOMAINS[ref]()[0])
    assertions = row["expected"]["assertions"]
    if change == "missing":
        del assertions[field]
    elif change == "short":
        assertions[field] = assertions[field][:-1]
    else:
        row["input"]["simulator"]["private_facts"][field] = assertions[field]
    publication.args["items"] = [row]
    with pytest.raises((AgentHubError, ValueError)):
        await trial.create_trial_run(**publication.args)
    publication.args["session"].flush.assert_not_awaited()
    publication.datasets.create_dataset.assert_not_awaited()


def test_legacy_support_contract_rejects_relabelled_trial(ref):
    data = {**_input_contract(), **trial_item(DOMAINS[ref]()[0])["input"]}
    _assert_refused(
        _validate(input_contract=data), CaseBudgetAdmissionReason.ENVIRONMENT_UNSUPPORTED
    )
    data["environment_ref"] = "support_customer"
    _assert_refused(
        _validate(input_contract=data), CaseBudgetAdmissionReason.INPUT_CONTRACT_INVALID
    )


async def _freeze(row, purpose="DEVELOPMENT"):
    manifest = _manifest()
    await _freeze_interactive(
        None,
        manifest,
        [row["input"]],
        workspace_id=uuid4(),
        purpose=purpose,
        budget_policy={},
        profile=None,
        pricing_id=None,
        seed=None,
        max_turns=None,
    )
    return manifest


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["HOLDOUT_VALIDATION", "RELEASE_GATE"])
async def test_registered_trial_remains_development_only(ref, purpose):
    row = trial_item(DOMAINS[ref]()[0])
    with pytest.raises(AgentHubError) as denied:
        await _freeze(row, purpose)
    assert denied.value.code == "INTERACTIVE_ENVIRONMENT_INVALID"


@pytest.mark.asyncio
async def test_strict_dev_publication_does_not_expand_legacy_admission(ref, publication):
    row = trial_item(DOMAINS[ref]()[0])
    manifest = await _freeze(row)
    assert manifest["interactive_environments"] == {ref: BINDING}
    _assert_refused(
        _validate(evaluator_manifest=manifest), CaseBudgetAdmissionReason.MANIFEST_UNKNOWN
    )
    publication.args["items"] = [row]
    publication.spec["evaluator_manifest"] = manifest
    assert await trial.create_trial_run(**publication.args) == publication.run.id
    assert publication.datasets.create_version.await_args.kwargs["items"] == [row]
    assert publication.datasets.publish_version.await_args.kwargs["strict"] is True


@pytest.mark.asyncio
async def test_other_registered_ref_with_same_kind_and_version_cannot_replace_domain(
    ref, publication
):
    (other,) = DOMAINS.keys() - {ref}
    publication.args["items"] = [trial_item(DOMAINS[ref]()[0])]
    publication.spec["evaluator_manifest"]["interactive_environments"] = {
        other: ENVIRONMENTS.binding(other)
    }
    with pytest.raises(ValueError, match="binding mismatch"):
        await trial.create_trial_run(**publication.args)
    publication.service.finalize_experiment.assert_awaited_once()
    publication.service.create_run.assert_not_awaited()
    publication.work.commit.assert_not_awaited()
