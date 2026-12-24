"""Pure in-memory projections. No simulator, experiment, database or model calls."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from packages.evaluation.execution_contract import METRIC_NAMES, VERSION
from packages.evaluation.execution_outcomes import evaluate_execution_outcomes, validate_contract
from packages.evaluation.interactive_driver import _episode_trajectory, _turn_trajectory
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.trajectory import build_trajectory_observation

RECALL, MET, SUBSEQUENT = METRIC_NAMES
A, B = "a" * 64, "b" * 64


def _requirement(digest=A, **extra):
    return {"tool": "lookup", "arguments_hash": digest, **extra}


def _contract(*required):
    return {"version": VERSION, "required": list(required or [_requirement()])}


def _score(obs, *required):
    before = deepcopy(obs)
    result = evaluate_execution_outcomes({"execution_contract": _contract(*required)}, obs)
    assert before == obs
    assert tuple(result) == METRIC_NAMES
    assert all(m.evaluator_version == VERSION for m in result.values())
    return result


def _missing(obs):
    for m in _score(obs).values():
        assert m.status == MetricStatus.NOT_AVAILABLE
        assert m.value is m.denominator is m.numerator is None
        assert m.sample_count == 0 and m.reason


def _project(steps, approvals=(), status="SUCCEEDED"):
    return build_trajectory_observation(
        steps=steps + [{"kind": "FINISH", "status": status}],
        terminal={"status": status},
        approvals=approvals,
        counters={
            "tool_call_count": sum(
                len(s["tool_identities"]) for s in steps if s["kind"] == "TOOL_PROPOSAL"
            )
        },
    )


def _batch(*items, explicit=True, tool="lookup"):
    names = [tool] * len(items)
    hashes = [digest for digest, _ in items]
    return [
        dict(
            kind="TOOL_PROPOSAL", status="SUCCEEDED", tool_identities=names, arguments_hashes=hashes
        ),
        dict(
            kind="TOOL_EXECUTE",
            status="SUCCEEDED",
            tool_identities=names,
            arguments_hashes=hashes if explicit else [],
            tool_results=[dict(tool_identity=tool, status=status) for _, status in items],
        ),
    ]


def _episode(*runs):
    turns = [
        dict(
            turn_index=i,
            run_id=str(i),
            trajectory=run,
            status=run["terminal_status"],
            executed_tool_sequence=run["executed_tool_sequence"],
        )
        for i, run in enumerate(runs)
    ]
    return dict(
        _episode_trajectory(turns),
        turns=turns,
        category="INTERACTIVE",
        executed_turn_count=len(turns),
        interactive_evidence={"tool_trace_complete": True},
    )


def _action(logical, status="SUCCEEDED"):
    fact = dict(
        approval_id=f"approval-{logical}",
        logical_action_id=logical,
        decision_status="APPROVED",
        execution_status=status,
        tool_identity="lookup",
        arguments_hash=A,
    )
    steps = [
        _batch((A, status))[0],
        dict(
            kind="ACTION",
            status=status,
            tool_identities=["lookup"],
            logical_action_ids=[logical],
            action_results=[dict(logical_action_id=logical, tool_identity="lookup", status=status)],
        ),
    ]
    return steps, fact


def test_contract_limits_and_old_cases():
    assert evaluate_execution_outcomes({}, {}) == {}
    for category in ["TOOL", "MULTI_STEP", "INTERACTIVE"]:
        validate_contract(_contract(*[_requirement(tool="题" * 128)] * 32), category=category)
    for turn in (0, 9):
        validate_contract(_contract(_requirement(turn_index=turn)), category="INTERACTIVE")


def test_manifest_enabled_sidecar_preserves_existing_scores():
    obs = _project(_batch((A, "FAILED")))
    old = EvaluatorRegistry().for_manifest(default_evaluator_manifest())
    new = EvaluatorRegistry().for_manifest(default_evaluator_manifest(execution_outcomes=True))
    plan = {"tool_identity": "lookup", "arguments": {}}
    baseline = old.evaluate("TOOL", plan, obs)
    assert new.evaluate("TOOL", plan, obs) == baseline
    scored = new.evaluate("TOOL", dict(plan, execution_contract=_contract()), obs)
    assert {k: v for k, v in scored.items() if k not in METRIC_NAMES} == baseline
    assert scored[MET].value == 0 and scored[RECALL].value == 0
    assert scored[SUBSEQUENT].denominator == 1


def test_coverage_does_not_clear_a_forbidden_execution():
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest(execution_outcomes=True))
    run = _project(_batch((A, "SUCCESS")) + _batch((B, "SUCCESS"), tool="extra"))
    expected = {"execution_contract": _contract()}
    # MULTI_STEP checks nested bans in its structured task evaluator.
    multi = registry.evaluate(
        "MULTI_STEP",
        dict(
            expected,
            steps=["lookup"],
            trajectory={"required_tools": ["lookup"], "forbidden_tools": ["extra"]},
        ),
        run,
    )
    assert multi[RECALL].value == multi[MET].value == 1
    assert multi["tool_trajectory_forbidden_clear"].value == multi["task_success"].value == 0
    assert multi["forbidden_tool_call_rate"].status == MetricStatus.NOT_APPLICABLE
    # INTERACTIVE exposes the top-level ban to trajectory-v1.
    interactive = registry.evaluate(
        "INTERACTIVE",
        dict(expected, assertions={}, required_tools=["lookup"], forbidden_tools=["extra"]),
        _episode(run),
    )
    assert interactive[RECALL].value == interactive[MET].value == 1
    assert interactive["forbidden_tool_call_rate"].value == 1
    assert interactive["trajectory_success"].value == 0


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED"])
def test_required_success_is_independent_of_run_completion(status):
    obs = _project(_batch((A, "SUCCESS")), status=status)
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest(execution_outcomes=True))
    result = registry.evaluate(
        "MULTI_STEP",
        dict(steps=["lookup"], terminal_status="SUCCEEDED", execution_contract=_contract()),
        obs,
    )
    assert result[RECALL].value == result[MET].value == 1
    assert result["task_success"].value == result["trajectory_success"].value == 0


def test_approved_write_inside_an_interactive_projection():
    steps, approval = _action("approved")
    obs = _episode(_project([]), _project(steps, [approval]))
    assert _score(obs, _requirement(turn_index=1))[MET].value == 1
    obs["interactive_evidence"]["approval_evidence_complete"] = False
    _missing(obs)


def test_incomplete_run_and_turn_metadata_never_imply_success():
    steps = _batch((A, "SUCCESS"))
    _missing(_project(steps, status="NEEDS_ATTENTION"))
    _missing(_project([dict(kind="APPROVAL_WAIT", status="SUCCEEDED"), *steps]))
    _missing(_project(steps) | {"tool_call_count": 0})
    _missing(_episode(_project(steps)) | {"terminal_agent_run_id": "other"})
    _missing(_episode(_project(steps)) | {"terminal_agent_status": "FAILED"})
    _missing(_project(steps) | {"observation_schema_version": 2})
    steps[0]["sequence_number"] = 2
    steps[1]["sequence_number"] = 1
    _missing(_project(steps))


def test_duplicate_provider_id_is_not_two_receipts():
    steps = _batch((A, "SUCCESS"), (A, "SUCCESS"))
    for result in steps[1]["tool_results"]:
        result["tool_call_id"] = "same"
    _missing(_project(steps))


def test_policy_filtered_empty_batch_has_no_effect():
    steps = _batch((A, "SUCCESS"))[:1]
    steps += [
        dict(kind="POLICY", status="SUCCEEDED"),
        dict(kind="TOOL_EXECUTE", status="SUCCEEDED"),
    ]
    assert _score(_project(steps))[MET].value == 0


@pytest.mark.parametrize("category", ["TOOL", "MULTI_STEP", "INTERACTIVE"])
def test_frozen_category_is_authoritative(category):
    run = _project(_batch((A, "SUCCESS")))
    interactive = _episode(run)
    plan = {"execution_contract": _contract()}
    valid, invalid = (interactive, run) if category == "INTERACTIVE" else (run, interactive)
    valid = {k: v for k, v in valid.items() if k != "category"}
    assert evaluate_execution_outcomes(plan, valid, category=category)[MET].value == 1
    conflict = "TOOL" if category != "TOOL" else "MULTI_STEP"
    for obs in (
        dict(valid, category=conflict),
        dict(invalid, category=category),
        dict(run, interactive_evidence={"tool_trace_complete": True}),
    ):
        metrics = evaluate_execution_outcomes(plan, obs, category=category)
        assert all(metrics[k].status == MetricStatus.NOT_AVAILABLE for k in METRIC_NAMES)


def test_real_turn_projection_binds_reordered_same_tool_by_local_id():
    run = SimpleNamespace(
        id="r", workspace_id="w", status="SUCCEEDED", tool_call_count=2, failure_code=None
    )

    def step(i, kind, **metadata):
        return SimpleNamespace(
            workspace_id=run.workspace_id,
            agent_run_id=run.id,
            sequence_number=i,
            kind=kind,
            status=run.status,
            safe_metadata=metadata,
        )

    rows = [
        step(
            1,
            "TOOL_PROPOSAL",
            tool_identities=["lookup", "lookup"],
            tool_call_ids=["first", "second"],
            arguments_hashes=[A, B],
        ),
        step(
            2,
            "TOOL_EXECUTE",
            tool_identities=["lookup", "lookup"],
            tool_call_ids=["second", "first"],
            tool_results=[
                dict(tool_identity="lookup", tool_call_id="second", status="SUCCESS"),
                dict(tool_identity="lookup", tool_call_id="first", status="ERROR"),
            ],
        ),
        step(3, "FINISH"),
    ]
    obs = json.loads(json.dumps(_episode(_turn_trajectory(run, rows, []))))
    assert _score(obs, _requirement(B, turn_index=0))[MET].value == 1
    assert _score(obs, _requirement(A, turn_index=0))[MET].value == 0
    assert _score(obs)[SUBSEQUENT].value == 0


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {**_contract(), "other": 0},
        {**_contract(), "version": "v2"},
        {**_contract(), "required": []},
        {**_contract(), "required": (_requirement(),)},
        _contract(*[_requirement()] * 33),
        _contract(None),
        _contract({"tool": "x"}),
        _contract(_requirement(unknown=False)),
        _contract(_requirement("A" * 64)),
        _contract(_requirement("a" * 63)),
        _contract(_requirement(A + "\n")),
        _contract(_requirement(1)),
        _contract(_requirement(tool=False)),
        *[
            _contract(_requirement(tool=t))
            for t in ("", "  ", "x" * 129, "a\nb", "\x7f", "x\u200b")
        ],
        *[_contract(_requirement(turn_index=i)) for i in (True, False, -1, 10, 1.0, None, "1")],
    ],
)
def test_contract_rejects_noncanonical_input(bad):
    with pytest.raises(ValueError):
        validate_contract(bad, category="INTERACTIVE")


@pytest.mark.parametrize("category", ["TOOL", "MULTI_STEP", "APPROVAL", "OTHER"])
def test_category_limits(category):
    with pytest.raises(ValueError):
        validate_contract(_contract(_requirement(turn_index=0)), category=category)
    if category not in ("TOOL", "MULTI_STEP"):
        with pytest.raises(ValueError):
            validate_contract(_contract(), category=category)


def test_physical_multiplicity_and_denominators():
    run = _project(_batch((A, "SUCCESS"), (B, "SUCCESS"), (A, "ERROR")))
    m = _score(run, _requirement(), _requirement(), _requirement(B))
    assert (m[RECALL].numerator, m[RECALL].denominator, m[RECALL].sample_count) == (2, 3, 1)
    assert (m[MET].value, m[MET].denominator) == (0, 1)
    assert (m[SUBSEQUENT].value, m[SUBSEQUENT].denominator) == (0, 1)


def test_reserved_turns_take_priority_and_must_exist():
    obs = _episode(_project(_batch((A, "SUCCESS"))), _project(_batch((A, "SUCCESS"))))
    free, pinned = _requirement(), _requirement(turn_index=0)
    for items in [(free, pinned), (pinned, free)]:
        assert _score(obs, *items)[MET].value == 1
    assert _score(obs, pinned, pinned)[RECALL].value == 0.5
    assert _score(obs, _requirement(turn_index=2))[MET].value == 0


def test_empty_confirmed_run_vs_missing_observation():
    for obs in (_project([]), _project(_batch((A, "SUCCESS"))[:1])):
        m = _score(obs)
        assert m[RECALL].value == m[MET].value == 0
        assert m[SUBSEQUENT].status == MetricStatus.NOT_APPLICABLE
    _missing({})
    _missing(build_trajectory_observation(steps=[], terminal={"status": "SUCCEEDED"}))


def test_local_binding_and_no_global_positional_join():
    first = _batch((A, "SUCCESS"), explicit=False)
    second = _batch((B, "SUCCESS"), explicit=False)
    assert _score(_project(first))[MET].value == 1
    _missing(_project(first[:1] + second))
    _missing(_project(_batch((A, "SUCCESS"), (B, "FAILED"), explicit=False)))
    _missing(_project(first[1:]))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda o: o.pop("execution_evidence"),
        lambda o: o.update(execution_evidence_complete=False),
        lambda o: o["executed_calls"][0].update(arguments_hash=B),
        lambda o: o["execution_evidence"][-1].update(status="FAILED"),
        lambda o: o["executed_tool_sequence"].clear(),
        lambda o: o["trajectory_steps"][1].update(index=True),
        lambda o: o["trajectory_steps"][1].update(tool_results=[]),
        lambda o: o["trajectory_steps"][0].update(arguments_hashes=[B]),
    ],
)
def test_inconsistent_projections_are_not_failures(mutation):
    obs = _project(_batch((A, "SUCCESS")))
    mutation(obs)
    _missing(obs)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda o: o["turns"][1].update(run_id="0"),
        lambda o: o["turns"][0].update(executed_tool_sequence=[]),
        lambda o: o["interactive_evidence"].update(tool_trace_complete=False),
        lambda o: o["executed_calls"][0].update(turn_index=False),
        lambda o: o["execution_evidence"][1].update(turn_index=1),
        lambda o: o["turns"][0]["trajectory"]["executed_calls"].clear(),
    ],
)
def test_turn_binding_conflicts(mutation):
    obs = _episode(_project(_batch((A, "SUCCESS"))), _project([]))
    mutation(obs)
    _missing(obs)


@pytest.mark.parametrize(
    "items",
    [
        [(A, "FAILED"), (A, "SUCCESS")],
        [(A, "SUCCESS"), (A, "FAILED")],
        [(A, "ERROR"), (B, "SUCCESS")],
        [(B, "SUCCESS"), (A, "ERROR")],
    ],
)
def test_batch_order_cannot_establish_a_subsequent_success(items):
    assert _score(_project(_batch(*items)))[SUBSEQUENT].value == 0


def test_later_batch_same_target_and_one_success_per_failure():
    failed = _project(_batch((A, "FAILED"), (A, "ERROR")))
    other = _project(_batch((B, "SUCCESS")))
    success = _project(_batch((A, "SUCCESS")))
    assert _score(_episode(failed, other))[SUBSEQUENT].value == 0
    rate = _score(_episode(failed, other, success))[SUBSEQUENT]
    assert (rate.numerator, rate.denominator, rate.sample_count) == (0, 2, 2)
    same_run = _project(
        _batch((A, "FAILED"), (A, "ERROR")) + _batch((B, "SUCCESS")) + _batch((A, "SUCCESS"))
    )
    rate = _score(_episode(same_run))[SUBSEQUENT]
    assert (rate.numerator, rate.denominator, rate.sample_count) == (1, 2, 2)
    assert _score(_project(_batch((A, "ERROR")) + _batch((A, "SUCCESS"))))[SUBSEQUENT].value == 1


def test_adjacent_runs_never_match_even_for_identical_arguments():
    failure = _batch((A, "ERROR"))
    success = _batch((A, "SUCCESS"))
    m = _score(_episode(_project(failure), _project(success)), _requirement(turn_index=1))
    assert m[RECALL].value == m[MET].value == 1
    assert m[SUBSEQUENT].status == MetricStatus.AVAILABLE
    assert (m[SUBSEQUENT].value, m[SUBSEQUENT].denominator) == (0, 1)

    # Both failures enter the denominator. Only the second can be matched,
    # even with a second success available in the later Run.
    m = _score(_episode(_project(failure), _project(failure + success + success)))
    rate = m[SUBSEQUENT]
    assert (rate.numerator, rate.denominator, rate.sample_count, rate.value) == (1, 2, 2, 0.5)


def test_unknown_is_a_barrier_not_a_failure_or_success():
    unknown = _project(_batch((A, "UNKNOWN_OUTCOME")), status="NEEDS_ATTENTION")
    m = _score(unknown)
    assert m[RECALL].value == m[MET].value == 0
    assert m[SUBSEQUENT].status == MetricStatus.NOT_AVAILABLE
    m = _score(_episode(_project(_batch((A, "ERROR"))), unknown, _project(_batch((A, "SUCCESS")))))
    assert m[RECALL].value == 1 and m[MET].value == 0
    assert m[SUBSEQUENT].value == 0 and m[SUBSEQUENT].denominator == 1


def test_unknown_barrier_is_not_reset_by_a_new_turn():
    pair = _batch((A, "ERROR")) + _batch((A, "SUCCESS"))
    interrupted = _project(
        pair + _batch((A, "ERROR")) + _batch((B, "UNKNOWN_OUTCOME")) + _batch((A, "SUCCESS")),
        status="NEEDS_ATTENTION",
    )
    result = _score(_episode(interrupted, _project(pair)))
    assert result[RECALL].value == 1 and result[MET].value == 0
    rate = result[SUBSEQUENT]
    assert (rate.numerator, rate.denominator, rate.sample_count) == (1, 3, 3)


def test_missing_per_call_status_or_conflicting_error_never_earns_success():
    for changes in [dict(status=None), dict(status="OTHER"), dict(error_code="FAILED")]:
        steps = _batch((A, "SUCCESS"))
        steps[-1]["tool_results"][0].update(changes)
        _missing(_project(steps))
    steps = _batch((A, "SUCCESS"))
    steps[-1]["tool_results"].clear()
    _missing(_project(steps))


def test_action_identity_and_approval_not_an_extra_execution():
    steps, fact = _action("a")
    run = _project(steps, [fact])
    assert _score(run)[MET].value == 1
    assert _score(run, _requirement(), _requirement())[RECALL].value == 0.5
    _missing(_project(steps, []))
    _missing(_project(steps[:1], [fact]))
    _missing(_project(steps + steps, [fact]))
    _missing(_project(steps, [fact, fact]))
    for change in [
        dict(decision_status="DENIED"),
        dict(execution_status="FAILED"),
        dict(arguments_hash=B),
        dict(logical_action_id="other"),
    ]:
        _missing(_project(steps, [{**fact, **change}]))


def test_same_args_new_logical_action_cannot_match_an_earlier_write():
    first, a = _action("one", "FAILED")
    second, b = _action("two")
    assert _score(_project(first + second, [a, b]))[SUBSEQUENT].value == 0
    assert _score(_project(first + _batch((A, "SUCCESS")), [a]))[SUBSEQUENT].value == 0


def test_unknown_approval_without_action_blocks_otherwise_satisfied_contract():
    steps, fact = _action("interrupted", "UNKNOWN_OUTCOME")
    m = _score(
        _project(_batch((B, "SUCCESS")) + steps[:1], [fact], "NEEDS_ATTENTION"), _requirement(B)
    )
    assert m[RECALL].value == 1 and m[MET].value == 0


@pytest.mark.parametrize("digest", [A, B], ids=["same_args", "other_args"])
@pytest.mark.parametrize("finish", [False, True])
def test_unordered_approval_cannot_gain_recovery_from_finish(digest, finish):
    _, fact = _action("interrupted", "UNKNOWN_OUTCOME")
    steps = [
        *_batch((digest, "ERROR")),
        dict(kind="APPROVAL_WAIT", status="SUCCEEDED"),
        *_batch((digest, "SUCCESS")),
    ]
    if finish:
        steps.append(dict(kind="FINISH", status="NEEDS_ATTENTION"))
    run = build_trajectory_observation(
        steps=steps,
        terminal={"status": "NEEDS_ATTENTION"},
        approvals=[fact],
        counters={"tool_call_count": 2},
    )
    result = _score(run, _requirement(digest))
    assert result[RECALL].value == 1 and result[MET].value == 0
    rate = result[SUBSEQUENT]
    assert (rate.numerator, rate.denominator) == (0, 1)

    pair = _project(_batch((B, "ERROR")) + _batch((B, "SUCCESS")))
    rate = _score(_episode(pair, run, pair))[SUBSEQUENT]
    assert (rate.numerator, rate.denominator) == (1, 3)


@pytest.mark.parametrize("approved", [False, True])
def test_ordered_unknown_preserves_only_matching_successes_before_it(approved):
    action, fact = _action("ordered", "UNKNOWN_OUTCOME")
    barrier = action if approved else _batch((A, "UNKNOWN_OUTCOME"))
    steps = (
        _batch((A, "ERROR"), (B, "ERROR"))
        + _batch((B, "SUCCESS"), (B, "SUCCESS"))
        + barrier
        + _batch((A, "SUCCESS"))
    )
    rate = _score(_project(steps, [fact] if approved else [], "NEEDS_ATTENTION"))[SUBSEQUENT]
    assert (rate.numerator, rate.denominator) == (1, 2)
