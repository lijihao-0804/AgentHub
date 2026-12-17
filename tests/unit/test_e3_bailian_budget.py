from decimal import Decimal

import pytest

from benchmarks.experiments.e3_support_optimization.bailian_budget import E3ModelBudget
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError


def test_experiment_budget_reserves_before_dispatch_and_refuses_duplicate(tmp_path):
    path = tmp_path / "e3.sqlite"
    budget = E3ModelBudget(path, experiment_id="control", limit_cny=Decimal("0.3"))
    budget._hold("a", 200_000)
    with pytest.raises(ModelAttemptBudgetError, match="already"):
        budget._hold("a", 1)
    with pytest.raises(ModelAttemptBudgetError, match="insufficient"):
        budget._hold("b", 100_001)

    assert budget._settle("a", 10, 5, "receipt") == Decimal("0.00006")
    budget._hold("b", 100_001)
    resumed = E3ModelBudget(path, experiment_id="control", limit_cny=Decimal("0.3"))
    with pytest.raises(ModelAttemptBudgetError, match="already"):
        resumed._hold("b", 1)
    with pytest.raises(ModelAttemptBudgetError, match="insufficient"):
        resumed._hold("c", 200_000)
    resumed._hold("c", 1)
    assert resumed.summary()["by_state"]["UNKNOWN"]["occupied_cny"] == "0.100001"


def test_provider_overrun_is_retained_and_stops_new_attempts(tmp_path):
    budget = E3ModelBudget(tmp_path / "e3.sqlite", experiment_id="control")
    budget._hold("a", 10)
    with pytest.raises(ModelAttemptBudgetError, match="exceeded"):
        budget._settle("a", 10, 10, "unexpected-receipt")
    with pytest.raises(ModelAttemptBudgetError, match="overrun"):
        budget._hold("b", 10)
