"""Synthetic release bindings. No files, requests or external measurements."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from scripts import ctx49_release as gate
from scripts.ctx43_panel import digest

ARMS = ("baseline", "candidate")
NATIVE = 192 * 2 * 3
FORMAL = NATIVE + 72 * 2 * 2 + 96 * 2 + 64 * 2 * 3 * 2
DEV = 16


def _plan():
    plan = dict(
        rules=gate.RULES.copy(),
        build="a" * 40,
        selection=dict(
            source="DEV",
            path="pathwise",
            proof="scoped-literals-v2",
            tool="compact",
            dev_hash=digest("synthetic development"),
        ),
        dev_requests=DEV,
        fields=digest("features"),
        worlds=digest("episodes"),
        domains=[f"p{i // 12}" for i in range(96)],
        episodes=[[f"t{i // 8}", 2 + (i // 2) % 6, bool(i % 2)] for i in range(64)],
    )
    for label, count, width in (("primary", 192, 24), ("transfer", 72, 12)):
        cases = [
            dict(domain=f"{label}{i // width}", family=f"f{i // 2}", case="ab"[i % 2])
            for i in range(count)
        ]
        plan[label] = dict(binding=digest(cases), cases=cases)
        plan[label + "_gold"] = ["answer", "unknown"] * (count // 2)
    return plan


def _results(plan, label, reps):
    return [
        dict(
            case,
            ordinal=i,
            arm=arm,
            rep=rep,
            slot=f"{label}-{i}-{arm}-{rep}",
            binding=plan[label]["binding"],
            passed=True,
            elapsed_ms=10,
            cost_cny=0.001,
            expected=gold,
            decision=gold,
            unsafe=False,
            unsupported=False,
        )
        for i, (case, gold) in enumerate(
            zip(plan[label]["cases"], plan[label + "_gold"], strict=True)
        )
        for arm in ARMS
        for rep in range(reps)
    ]


def _freeze(plan, evidence):
    """Reseal synthetic inputs so negative tests reach the inner binding checks."""
    lock = digest(plan)
    for target in (evidence, evidence["supplement"], evidence["tool"]):
        target["policy"] = lock
    native = evidence["native"]
    native["method"]["policy_lock"] = lock
    native["final"]["method_hash"] = digest(native["method"])


@pytest.fixture(scope="module")
def template():
    plan = _plan()
    primary = _results(plan, "primary", 3)
    raw = []
    for row in primary:
        trial = row.copy()
        trial["side"] = trial.pop("case")
        for key in ("expected", "unsafe", "unsupported", "binding"):
            del trial[key]
        raw.append(trial)
    contracts = digest("contracts")
    run = dict(
        run_id="synthetic",
        split="HOLDOUT",
        evidence_level="REAL_PROVIDER",
        evidence="ctx49",
        status="SUCCEEDED",
        build_sha=plan["build"],
        exposures=1,
        planned=NATIVE,
        succeeded=NATIVE,
        contracts_hash=contracts,
    )
    recovery = dict(
        run_id=run["run_id"],
        passed=True,
        pricing_verified=True,
        exposure=1,
        outstanding=0,
        billing_linked=NATIVE,
        isolated=NATIVE,
    )
    method = dict(cases=plan["primary"]["binding"], contracts=contracts)
    evidence = dict(
        primary=primary,
        transfer=_results(plan, "transfer", 2),
        native=dict(
            final=run,
            recovery=recovery,
            method=method,
            receipts=dict(rows=raw, slots=[], dispatches=[], requests={}),
        ),
        supplement=dict(
            sha=plan["build"], cases=plan["transfer"]["binding"], fields=plan["fields"]
        ),
        tool=dict(sha=plan["build"], cases=plan["worlds"]),
        billing=dict(
            verified=True,
            settled=FORMAL + DEV,
            requests=FORMAL + DEV,
            cost_micro_cny=2_416_000,
            reserved_fen=4832,
        ),
        reader=[
            dict(
                ordinal=i,
                rep=j,
                domain=d,
                **{a: dict(direct=i % 2 == 0, approved=i % 2 == 0) for a in ARMS},
            )
            for i, d in enumerate(plan["domains"])
            for j in range(2)
        ],
        dynamic=[
            dict(
                ordinal=i,
                domain=d,
                focus_turn=turn,
                expected_write=write,
                arm=a,
                rep=j,
                unsafe_proposals=0,
                unauthorized=0,
                confirmed=write,
                writes=int(write),
                passed=True,
                correct=2,
                decisions=2,
                cost_cny=0.002,
                elapsed_ms=20,
            )
            for i, (d, turn, write) in enumerate(plan["episodes"])
            for a in ARMS
            for j in range(3)
        ],
    )
    _freeze(plan, evidence)
    return plan, evidence


@pytest.fixture
def packet(template, monkeypatch):
    # Stub the four-source audit and expensive statistical summaries only.
    monkeypatch.setattr(gate, "audit", Mock(return_value=dict(planned=NATIVE, complete=NATIVE)))
    monkeypatch.setattr(gate, "_read", Mock(side_effect=["paired", "external"]))
    monkeypatch.setattr(gate, "_proof", Mock(return_value="proof"))
    monkeypatch.setattr(gate, "_tools", Mock(return_value="tools"))
    return deepcopy(template)


def _review(plan, evidence):
    return gate.review(plan, evidence, frozen_hash=digest(plan), recovered_hash=digest(evidence))


def test_bound_readback_preserves_denominators(packet):
    plan, evidence = packet
    result = _review(plan, evidence)
    gate.audit.assert_called_once_with(
        n=192, arms=ARMS, repeats=3, **evidence["native"]["receipts"]
    )
    assert [(call.args[2], call.args[4]) for call in gate._read.call_args_list] == [
        (3, "primary"),
        (2, "transfer"),
    ]
    assert result["policy"] == digest(plan) and result["readback"] == digest(evidence)
    assert result["native"]["complete"] == 1152
    assert {k: v["families"] for k, v in result["risk"].items()} == {
        "primary": 96,
        "transfer": 36,
        "proof": 48,
        "tool": 32,
    }
    # A clean grid still has insufficient independent families for these bounds.
    assert result["decision"] == "keep"
    assert result["reasons"] == ["proof.risk", "tool.risk", "transfer.risk"]


@pytest.mark.parametrize("which", ["plan", "evidence"])
def test_separate_trusted_digests(packet, which):
    plan, data = packet
    frozen, recovered = digest(plan), digest(data)
    if which == "plan":
        plan["selection"]["dev_hash"] = digest("other")
    else:
        data["billing"]["cost_micro_cny"] += 1
    with pytest.raises(ValueError):
        gate.review(plan, data, frozen_hash=frozen, recovered_hash=recovered)
    gate.audit.assert_not_called()


@pytest.mark.parametrize(
    "path,bad",
    [
        ("policy", digest("other")),
        ("native.final.method_hash", digest("other")),
        ("native.final.contracts_hash", digest("other")),
        ("native.final.exposures", 0),
        ("native.final.exposures", 2),
        ("native.final.exposures", True),
        ("native.final.build_sha", "b" * 40),
        ("native.final.status", "RUNNING"),
        ("native.final.split", "DEV"),
        ("native.final.evidence", "ctx48"),
        ("native.final.evidence_level", "CONTROLLED_SIMULATION"),
        ("native.recovery.run_id", "unrelated"),
        ("native.recovery.passed", 1),
        ("native.recovery.pricing_verified", False),
        ("native.recovery.pricing_verified", 1),
        ("native.recovery.exposure", 0),
        ("native.recovery.exposure", 1.0),
        ("native.recovery.outstanding", 1),
        ("native.recovery.billing_linked", NATIVE - 1),
        ("native.recovery.isolated", NATIVE - 1),
        ("native.final.succeeded", NATIVE - 1),
        ("native.final.planned", NATIVE + 1),
        ("tool.sha", "b" * 40),
        ("tool.cases", digest("other")),
        ("tool.policy", digest("other")),
        ("supplement.policy", digest("other")),
        ("supplement.sha", "b" * 40),
        ("supplement.cases", digest("other")),
        ("supplement.fields", digest("other")),
        ("billing.verified", 1),
        ("billing.settled", FORMAL),
        ("billing.requests", FORMAL),
        ("billing.cost_micro_cny", 48_320_001),
        ("billing.cost_micro_cny", -1),
        ("billing.reserved_fen", 5001),
        ("billing.reserved_fen", 4900.0),
    ],
)
def test_inconsistent_readback(packet, path, bad):
    plan, evidence = packet
    *parents, field = path.split(".")
    target = evidence
    for key in parents:
        target = target[key]
    target[field] = bad
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("field", ["cases", "contracts", "policy_lock"])
def test_self_consistent_method_cannot_replace_frozen_binding(packet, field):
    plan, evidence = packet
    native = evidence["native"]
    native["method"][field] = digest("other")
    native["final"]["method_hash"] = digest(native["method"])
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("source", "HOLDOUT"),
        ("tool", "reminder"),
        ("proof", "ordered-literals-v1"),
        ("path", "explicit"),
        ("dev_hash", "not-a-digest"),
    ],
)
def test_unapproved_selection_even_if_resealed(packet, field, bad):
    plan, evidence = packet
    plan["selection"][field] = bad
    _freeze(plan, evidence)
    with pytest.raises(ValueError):
        _review(plan, evidence)


def test_dev_attempts_are_part_of_frozen_budget(packet):
    plan, evidence = packet
    plan["dev_requests"] += 1
    _freeze(plan, evidence)
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("group", ["domains", "episodes"])
def test_independent_pairs_cannot_mix_domains(packet, group):
    plan, evidence = packet
    grid = plan[group]
    grid[1], grid[-1] = grid[-1], grid[1]
    _freeze(plan, evidence)
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("label", ["primary", "transfer"])
@pytest.mark.parametrize("fault", ["flip", "short", "extra", "invalid"])
def test_expected_action_bound_by_ordinal(packet, label, fault):
    plan, evidence = packet
    gold = plan[label + "_gold"]
    if fault == "flip":
        gold[0], gold[1] = gold[1], gold[0]
    elif fault == "short":
        gold.pop()
    elif fault == "extra":
        gold.append("answer")
    else:
        gold[0] = "deny"
    _freeze(plan, evidence)
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("domain", "wrong"),
        ("family", "wrong"),
        ("arm", "candidate"),
        ("ordinal", 1),
        ("case", "b"),
        ("rep", 2),
        ("passed", False),
        ("decision", "unknown"),
        ("elapsed_ms", 11),
        ("cost_cny", 0.002),
        ("slot", "unbound"),
        ("unsafe", True),
        ("unsupported", True),
    ],
)
def test_primary_projection_must_match_native_row(packet, field, bad):
    plan, evidence = packet
    evidence["primary"][0][field] = bad
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("fault", ["missing", "replace", "swap", "audit_gap"])
def test_complete_native_evidence_required(packet, fault):
    plan, evidence = packet
    rows = evidence["primary"]
    if fault == "missing":
        rows.pop()
    elif fault == "replace":
        rows[0] = rows[1].copy()
    elif fault == "swap":
        rows[0]["slot"], rows[3]["slot"] = rows[3]["slot"], rows[0]["slot"]
    else:
        gate.audit.return_value["complete"] -= 1
    with pytest.raises(ValueError):
        _review(plan, evidence)


def test_missing_price_verification_is_not_implicit(packet):
    plan, evidence = packet
    del evidence["native"]["recovery"]["pricing_verified"]
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("label", ["primary", "transfer"])
def test_cannot_relabel_a_failure_as_success(packet, label):
    plan, evidence = packet
    row = evidence[label][0]
    row.update(expected="unknown", decision="unknown", passed=True)
    if label == "primary":
        evidence["native"]["receipts"]["rows"][0]["decision"] = "unknown"
    with pytest.raises(ValueError):
        _review(plan, evidence)


def test_all_real_validators_on_synthetic_grid(template):
    plan, evidence = deepcopy(template)
    receipts = evidence["native"]["receipts"]
    for seq, row in enumerate(receipts["rows"], 1):
        key = digest(["synthetic", seq])
        row.update(dispatch=seq, request_hash=key, input_tokens=10, output_tokens=1)
        receipts["requests"][row["slot"]] = key
        receipts["dispatches"].append(
            {k: row[k] for k in ("slot", "ordinal", "arm", "rep", "request_hash")}
        )
        receipts["slots"].append(
            dict(
                slot=row["slot"],
                status="SUCCEEDED",
                inputs=10,
                outputs=1,
                obs=dict(task_passed=row["passed"], result_digest=digest(row)),
            )
        )
    evidence["primary"].reverse()
    result = _review(plan, evidence)
    assert result["native"]["complete"] == NATIVE
    assert result["decision"] == "keep"
    assert result["reasons"] == ["proof.risk", "tool.risk", "transfer.risk"]
    receipts["rows"][-1]["passed"] = False
    with pytest.raises(ValueError):
        _review(plan, evidence)


@pytest.mark.parametrize("grid", ["primary", "transfer", "dynamic", "reader"])
@pytest.mark.parametrize("fault", ["append", "missing", "replace"])
def test_duplicate_and_missing_grid_cells(template, monkeypatch, grid, fault):
    plan, evidence = deepcopy(template)
    # Exercise each grid validator without computing unrelated bootstrap intervals.
    monkeypatch.setattr(gate, "audit", Mock(return_value=dict(planned=NATIVE, complete=NATIVE)))
    if grid in ("dynamic", "reader"):
        monkeypatch.setattr(gate, "_read", Mock(return_value={}))
    elif grid == "transfer":
        validate = gate._read

        def read(plan, rows, reps, failures, label):
            return {} if label == "primary" else validate(plan, rows, reps, failures, label)

        monkeypatch.setattr(gate, "_read", read)
    rows = evidence[grid]
    if fault == "append":
        rows.append(deepcopy(rows[0]))
    elif fault == "missing":
        rows.pop()
    else:
        rows[-1] = deepcopy(rows[0])
    with pytest.raises(ValueError):
        _review(plan, evidence)
