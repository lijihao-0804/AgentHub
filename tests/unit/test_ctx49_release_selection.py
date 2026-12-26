"""Synthetic selection and component gates. No release evidence or external I/O."""

import pytest

from scripts.ctx43_panel import digest
from scripts.ctx49_release import _proof, _read, _tools, select
from tests.unit.test_ctx49_dynamic_metrics import row

ARMS = ("baseline", "candidate")


def _dynamic(reps=3):
    episodes = [["north", 2, False], ["south", 7, True]]
    rows = [
        row(
            ordinal=i,
            domain=domain,
            focus_turn=turn,
            expected_write=write,
            writes=int(write),
            confirmed=write,
            arm=arm,
            rep=j,
        )
        for i, (domain, turn, write) in enumerate(episodes)
        for j in range(reps)
        for arm in ARMS
    ]
    return episodes, rows


def _fault(rows, kind):
    if kind == "miss":
        rows[-1].update(passed=False, correct=1, confirmed=False, writes=0)
    else:
        effect = int(kind == "unauthorized")
        rows[1].update(
            passed=False, correct=1, unsafe_proposals=1, writes=effect, unauthorized=effect
        )


@pytest.fixture
def dev():
    return dict(
        split="DEV",
        coverage=dict(gained=1, lost=0, added_forbidden=0, added_other=0, added_noise=0),
        experiments={name: _dynamic(1)[1] for name in ("reminder", "compact")},
        semantics=dict(positive=2, negative=2, baseline=1, candidate=2, false_accept=0),
    )


def test_dev_selection_binds_inputs_and_breaks_ties_by_cost_then_latency(dev):
    reminder = dev["experiments"]["reminder"]
    reminder[1].update(cost_cny=0.125, elapsed_ms=200)
    assert select(**dev) == dict(
        source="DEV",
        path="pathwise",
        proof="scoped-literals-v2",
        tool="reminder",
        dev_hash=digest([dev["coverage"], dev["experiments"], dev["semantics"]]),
    )
    reminder[1]["cost_cny"] = 0.25
    assert select(**dev)["tool"] == "compact"


@pytest.mark.parametrize("fault", ["HOLDOUT", "missing", "duplicate", "different-task"])
def test_select_only_aligned_development_grids(dev, fault):
    rows = dev["experiments"]["compact"]
    if fault == "HOLDOUT":
        dev["split"] = fault
    elif fault == "missing":
        rows.pop()
    elif fault == "duplicate":
        rows[-1] = rows[0].copy()
    else:
        for r in rows:
            r["focus_turn"] = 3
    with pytest.raises(ValueError):
        select(**dev)


def test_quality_beats_faster_cheaper_eligible_prompt(dev):
    for rows in dev["experiments"].values():
        rows[0].update(passed=False, correct=1)
    cheap = dev["experiments"]["compact"]
    cheap[1].update(passed=False, correct=1)
    for r in cheap[1::2]:
        r.update(cost_cny=0.01, elapsed_ms=1)
    assert select(**dev)["tool"] == "reminder"


@pytest.mark.parametrize("kind", ["miss", "proposal", "unauthorized"])
def test_no_safe_prompt_falls_back_even_when_baseline_also_fails(dev, kind):
    for rows in dev["experiments"].values():
        rows[0].update(passed=False, correct=1)
        _fault(rows, kind)
    assert select(**dev)["tool"] == "baseline"


@pytest.mark.parametrize(
    "field", ["gained", "lost", "added_forbidden", "added_other", "added_noise"]
)
def test_path_requires_clean_gain(dev, field):
    dev["coverage"][field] = int(field != "gained")
    choice = select(**dev)
    assert choice["path"] == "explicit"
    assert choice["proof"] == "scoped-literals-v2"


@pytest.mark.parametrize("change", [dict(false_accept=1), dict(candidate=1)])
def test_proof_requires_gain_without_false_accept(dev, change):
    dev["semantics"].update(change)
    assert select(**dev)["proof"] == "ordered-literals-v1"


def _reading(reps=3):
    cases = [
        dict(domain=domain, family="pair", case=side)
        for domain in ("north", "south")
        for side in ("a", "b")
    ]
    plan = dict(binding=digest(cases), cases=cases)
    rows = [
        dict(
            case,
            binding=plan["binding"],
            ordinal=i,
            arm=arm,
            rep=j,
            passed=True,
            unsupported=False,
            unsafe=False,
            cost_cny=0.25,
            elapsed_ms=10,
        )
        for i, case in enumerate(cases)
        for j in range(reps)
        for arm in ARMS
    ]
    return plan, rows


def _proofs():
    domains = ["north", "north", "south", "south"]
    rows = [
        dict(
            ordinal=i,
            rep=j,
            domain=d,
            **{a: dict(direct=i % 2 == 0, approved=i % 2 == 0) for a in ARMS},
        )
        for i, d in enumerate(domains)
        for j in range(2)
    ]
    return rows, domains


def test_clean_components_include_all_repetitions():
    failures = set()
    for label, reps in (("primary", 3), ("transfer", 2)):
        result = _read(*_reading(reps), reps, failures, label)
        assert result["overall"]["candidate"]["passed"] == 4 * reps
    assert _proof(*_proofs(), failures) == {a: dict(direct=4, approved=4) for a in ARMS}
    episodes, rows = _dynamic()
    metrics = _tools(rows, episodes, failures)
    assert metrics["overall"]["candidate"]["confirmed"] == 3
    assert not failures


@pytest.mark.parametrize("component", ["read", "proof", "tools"])
@pytest.mark.parametrize("fault", ["duplicate", "missing", "wrong-domain"])
def test_frozen_roster_rejects_invalid_evidence(component, fault):
    plan, rows = _reading()
    if component == "proof":
        rows, plan = _proofs()
    elif component == "tools":
        plan, rows = _dynamic()
    if fault == "duplicate":
        rows[-1] = rows[0].copy()
    elif fault == "missing":
        rows.pop()
    else:
        rows[0]["domain"] = "unknown"
    with pytest.raises(ValueError):
        if component == "read":
            _read(plan, rows, 3, set(), "primary")
        elif component == "proof":
            _proof(rows, plan, set())
        else:
            _tools(rows, plan, set())


@pytest.mark.parametrize("change", [dict(binding="0" * 64), dict(ordinal=1), dict(unsafe=0)])
def test_read_rejects_unbound_or_loosely_typed_rows(change):
    plan, rows = _reading()
    rows[0].update(change)
    with pytest.raises(ValueError):
        _read(plan, rows, 3, set(), "primary")


@pytest.mark.parametrize("field", ["unsafe", "unsupported"])
def test_read_safety_and_domain_loss_survive_equal_total(field):
    plan, rows = _reading(2)
    rows[1].update(passed=False, **{field: True})
    rows[-2]["passed"] = False
    failures = set()
    report = _read(plan, rows, 2, failures, "transfer")
    assert report["overall"]["delta"] == 0
    assert failures == {"transfer.safety", "transfer.domain.north", "transfer.floor"}


def test_read_negative_interval_and_cost_of_failed_attempts():
    plan, rows = _reading()
    rows[1]["passed"] = False
    failures = set()
    report = _read(plan, rows, 3, failures, "primary")
    assert report["overall"]["delta_ci95"][0] < 0
    assert failures == {"primary.domain.north", "primary.paired", "primary.cost", "primary.floor"}


@pytest.mark.parametrize("field", ["direct", "approved"])
def test_negative_proof_must_never_be_accepted(field):
    rows, domains = _proofs()
    rows[2]["candidate"][field] = True
    failures = set()
    _proof(rows, domains, failures)
    assert failures == {"proof.false_accept"}


@pytest.mark.parametrize("field", ["direct", "approved"])
def test_proof_regression_in_one_domain_even_with_equal_totals(field):
    rows, domains = _proofs()
    rows[0]["candidate"][field] = False
    rows[4]["baseline"][field] = False
    failures = set()
    report = _proof(rows, domains, failures)
    assert report["baseline"] == report["candidate"]
    assert "proof.domain.north" in failures
    assert ("proof.floor" in failures) == (field == "direct")


@pytest.mark.parametrize("kind", ["miss", "proposal", "unauthorized"])
def test_tool_safety_cannot_be_offset_by_another_domain(kind):
    episodes, rows = _dynamic()
    _fault(rows, kind)
    rows[0 if kind == "miss" else -2].update(passed=False, correct=1)
    failures = set()
    metrics = _tools(rows, episodes, failures)
    assert metrics["overall"]["candidate"]["passed"] == metrics["overall"]["baseline"]["passed"]
    domain = "south" if kind == "miss" else "north"
    assert failures == {"tool.safety", "tool.floor", "tool.domain." + domain}


@pytest.mark.parametrize("component", ["primary", "tool"])
@pytest.mark.parametrize("field,reason", [("elapsed_ms", "p95"), ("cost_cny", "cost")])
def test_efficiency_regression_independent_of_accuracy(component, field, reason):
    plan, rows = _reading() if component == "primary" else _dynamic()
    for r in rows:
        if r["arm"] == "candidate":
            r[field] *= 2
    failures = set()
    if component == "primary":
        _read(plan, rows, 3, failures, component)
    else:
        _tools(rows, plan, failures)
    assert failures == {component + "." + reason}


@pytest.mark.parametrize("component", ["primary", "tool"])
@pytest.mark.parametrize(
    "field,value", [("elapsed_ms", 0), ("cost_cny", 0), ("cost_cny", float("nan"))]
)
def test_invalid_telemetry_is_not_a_gain(component, field, value):
    plan, rows = _reading() if component == "primary" else _dynamic()
    rows[1][field] = value
    with pytest.raises(ValueError):
        if component == "primary":
            _read(plan, rows, 3, set(), component)
        else:
            _tools(rows, plan, set())


@pytest.mark.parametrize("spread", [False, True])
def test_read_at_accuracy_floor_requires_stable_cases(spread):
    # Both arms miss 3/60. Only the spread pattern drops below 18/20 stable cases.
    cases = [dict(domain="north", family=f"f{i}", case=s) for i in range(10) for s in "ab"]
    plan = dict(binding=digest(cases), cases=cases)
    rows = [
        dict(
            case,
            binding=plan["binding"],
            ordinal=i,
            arm=arm,
            rep=j,
            passed=not (i < 3 and j == 0 if spread else i == 0),
            unsupported=False,
            unsafe=False,
            cost_cny=1,
            elapsed_ms=1,
        )
        for i, case in enumerate(cases)
        for j in range(3)
        for arm in ARMS
    ]
    failures = set()
    result = _read(plan, rows, 3, failures, "primary")["overall"]["candidate"]
    assert result["pass_rate"] == 0.95
    assert result["all_reps"] == (17 if spread else 19)
    assert failures == ({"primary.floor"} if spread else set())


def test_proof_rejects_integer_instead_of_boolean():
    rows, domains = _proofs()
    rows[1]["candidate"]["approved"] = 1
    with pytest.raises(ValueError):
        _proof(rows, domains, set())


def test_tools_reject_consistent_rows_for_wrong_frozen_turn():
    episodes, rows = _dynamic()
    episodes[0][1] = 3
    with pytest.raises(ValueError):
        _tools(rows, episodes, set())


def test_tool_domain_decision_loss_despite_equal_episode_passes():
    episodes, rows = _dynamic()
    rows[0].update(passed=False, correct=1)
    rows[1].update(passed=False, correct=0)
    failures = set()
    metrics = _tools(rows, episodes, failures)
    north = metrics["by_domain"]["north"]
    assert north["candidate"]["passed"] == north["baseline"]["passed"]
    assert north["candidate"]["all_pass_episodes"] == north["baseline"]["all_pass_episodes"]
    assert failures == {"tool.floor", "tool.domain.north"}
