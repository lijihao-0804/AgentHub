"""Freeze opt-in tool evidence, including budgeted pilots and historical replay."""

import pytest

from packages.evaluation.case_budget_admission import (
    CaseBudgetAdmissionReason as Reason,
)
from packages.evaluation.case_budget_admission import InteractiveCaseBudgetCandidate
from packages.evaluation.execution_contract import MANIFEST_KEY, METRIC_NAMES, VERSION
from packages.evaluation.interactive_driver import _episode_trajectory
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from tests.unit.test_case_budget_admission import (
    _assert_refused,
    _expected,
    _manifest,
    _query_customer_tool,
    _validate,
)
from tests.unit.test_e4_multiturn_trajectory import _fixture, _turn


def _contract(tool="query_customer", turn_index=0):
    return {
        "version": VERSION,
        "required": [{"tool": tool, "arguments_hash": f"{1:064x}", "turn_index": turn_index}],
    }


def _pinned():
    manifest = _manifest()
    manifest["evaluator_versions"][MANIFEST_KEY] = VERSION
    return manifest


def _check(expected, **kw):
    return _validate(
        expected=expected,
        evaluator_manifest=kw.pop("evaluator_manifest", _pinned()),
        resolved_tools=(_query_customer_tool(),),
        supports_local_function_tools=True,
        **kw,
    )


def test_budget_admission_requires_frozen_contract_and_existing_authority():
    legacy = _expected()
    case = {**legacy, "execution_contract": _contract()}
    for expected in (legacy, case):
        assert isinstance(_check(expected), InteractiveCaseBudgetCandidate)
    _assert_refused(_check(case, evaluator_manifest=_manifest()), Reason.MANIFEST_INCOMPLETE)
    _assert_refused(_check(dict(case, execution_contract=None)), Reason.INPUT_CONTRACT_INVALID)
    _assert_refused(
        _check(dict(case, execution_contract=_contract(turn_index=3))),
        Reason.INPUT_CONTRACT_INVALID,
    )
    _assert_refused(
        _check(dict(case, execution_contract=_contract("create_ticket"))), Reason.TOOLS_UNSUPPORTED
    )
    _assert_refused(
        _validate(expected=case, evaluator_manifest=_pinned()), Reason.TOOLS_UNSUPPORTED
    )


@pytest.mark.parametrize("bad", [False, 1, None, "v2"])
def test_no_silent_version_upgrade_or_downgrade(bad):
    manifest = _pinned()
    manifest["evaluator_versions"][MANIFEST_KEY] = bad
    _assert_refused(
        _check(_expected(), evaluator_manifest=manifest), Reason.MANIFEST_VERSION_UNSUPPORTED
    )
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        EvaluatorRegistry().for_manifest(manifest)


@pytest.mark.parametrize("schema", [None, 2, 3.0, 4])
def test_execution_evidence_requires_current_persisted_schema(schema):
    manifest = default_evaluator_manifest(execution_outcomes=True)
    manifest["observation_schema_version"] = schema
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        EvaluatorRegistry().for_manifest(manifest)


@pytest.mark.parametrize("key", ["interactive-evaluator", "trajectory-evaluator", "tool-evaluator"])
def test_new_outcome_manifest_cannot_fall_back_to_pre_interactive_versions(key):
    manifest = default_evaluator_manifest(execution_outcomes=True)
    del manifest["evaluator_versions"][key]
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        EvaluatorRegistry().for_manifest(manifest)


def test_legacy_manifest_missing_interactive_only_allows_legacy_unavailable_semantics():
    manifest = default_evaluator_manifest()
    del manifest["evaluator_versions"]["interactive-evaluator"]
    legacy = EvaluatorRegistry().for_manifest(manifest)
    assert (
        legacy.evaluate("INTERACTIVE", {}, {})["task_success"].status == MetricStatus.NOT_AVAILABLE
    )
    with pytest.raises(ValueError, match="VERSION_MISMATCH"):
        legacy.evaluate("INTERACTIVE", {"execution_contract": _contract()}, {})


def test_registry_requires_exact_feature_set():
    legacy = default_evaluator_manifest()
    new = default_evaluator_manifest(execution_outcomes=True)
    for first, second in [(legacy, new), (new, legacy)]:
        registry = EvaluatorRegistry().for_manifest(first)
        with pytest.raises(ValueError, match="VERSION_MISMATCH"):
            registry.validate_manifest(second)


def test_mixed_split_no_implicit_score_and_no_registry_state_bleed():
    turn = _turn(0, _fixture("query_customer"))
    observation = {
        **_episode_trajectory([turn]),
        "turns": [turn],
        "executed_turn_count": 1,
        "interactive_evidence": {"tool_trace_complete": True},
    }
    expected = {"assertions": {}, "required_tools": ["query_customer"]}
    new = dict(expected, execution_contract=_contract())
    original = EvaluatorRegistry()
    bound = original.for_manifest(default_evaluator_manifest(execution_outcomes=True))
    legacy = bound.for_manifest(default_evaluator_manifest())
    for registry in (original, legacy):
        with pytest.raises(ValueError, match="VERSION_MISMATCH"):
            registry.evaluate("INTERACTIVE", new, observation)
    old = legacy.evaluate("INTERACTIVE", expected, observation)
    assert bound.evaluate("INTERACTIVE", expected, observation) == old
    assert not set(METRIC_NAMES) & old.keys()
    result = bound.evaluate("INTERACTIVE", new, observation)
    assert result["task_success"] == old["task_success"]
    for key in METRIC_NAMES:
        assert result[key].evaluator_version == VERSION == bound.version_for_metric(key)
        assert not bound.definition_for(key).task_success_relevant
    assert result["execution_contract_met"].value == 1
    assert result["verified_execution_recall"].value == 1
    assert result["matched_subsequent_success_rate"].status == MetricStatus.NOT_APPLICABLE
    assert "causal_recovery_rate" not in result
    # A shorter projection can neither prove success nor be scored as a regular tool case.
    del observation["turns"]
    missing = bound.evaluate("INTERACTIVE", new, observation)
    assert all(missing[key].status == MetricStatus.NOT_AVAILABLE for key in METRIC_NAMES)
