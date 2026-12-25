"""Closed trials must not fall through to an ordinary outbound worker gateway."""

from contextvars import copy_context
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.evaluation.environments.business import (
    TrialBinding,
    bind_business_turn,
    bind_trial,
    consume_business_turn,
    trial_adapter,
)
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial


@pytest.fixture
def trial(tmp_path):
    case = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "one", 1)
    budget = admit_mixed_trial(
        frozenset({"refund_synthetic"}), model=SYNTHETIC_MODEL, requests_per_turn=1
    )
    bound = TrialBinding(
        tmp_path,
        case.workspace_id,
        uuid4(),
        case.run_id,
        budget,
        frozenset({"x"}),
        frozenset({case.variant_id, uuid4()}),
    )
    return case, bound


def test_no_default_transport_for_trial(trial):
    _, binding = trial
    assert trial_adapter() is None
    with bind_trial(binding), pytest.raises(PermissionError):
        trial_adapter()
    assert trial_adapter() is None


def test_turn_identity_is_claimed_once_across_tasks(trial):
    case, binding = trial
    adapter = object()
    with bind_trial(replace(binding, adapter=adapter)):
        with bind_business_turn(case, 2, "visible"):
            copy = copy_context()
            with pytest.raises(PermissionError):
                consume_business_turn(object())
            assert copy.run(consume_business_turn, adapter) == (case, 2, "visible")
            with pytest.raises(PermissionError):
                consume_business_turn(adapter)
        with bind_business_turn(case, 3, "cancelled"):
            stale = copy_context()
        with pytest.raises(PermissionError):
            stale.run(consume_business_turn, adapter)
    with pytest.raises(PermissionError):
        copy.run(trial_adapter)
    assert trial_adapter() is None
