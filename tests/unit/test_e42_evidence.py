"""Hand-built synthetic lookup-only trials. No datasets, stored receipts or services."""

import json
from copy import deepcopy

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.datasets import validate_dataset_items
from packages.evaluation.environments.business import evidence_mask, fact_hash
from packages.evaluation.environments.trial_verdict import review_transaction
from scripts.eval41_trials import trial_item
from scripts.eval42_evidence import _nearest, summarize_evidence


@pytest.mark.parametrize(
    "mask,choices,kind,tied",
    [
        (4, [3, 4], "exact", False),
        (1, [3], "missing", False),
        (7, [3, 4], "redundant", False),
        (8, [3], "wrong", False),
        (5, [3], "mixed", False),
        (0, [1, 2], "missing", True),
        (3, [1, 2], "redundant", True),
        (1, [2, 13], "ambiguous", True),
        (1, [0], "redundant", False),
        (0, [0], "exact", False),
    ],
)
def test_minimum_symmetric_difference(mask, choices, kind, tied):
    assert _nearest(mask, choices) == (kind, tied)
    assert _nearest(mask, choices[::-1]) == (kind, tied)


def _plan(split):
    turns = []
    for i, (answer, choices) in enumerate(
        [
            ("42页", [["a", "b"], ["c"]]),
            ("42页", [["a", "b"]]),
            ("无提问", [[]]),
            ("缺证", [[]]),
            ("42页", [["b"], ["a", "c", "d"]]),
        ]
    ):
        turns.append(
            dict(
                message=f"synthetic-private-{i}",
                event="none",
                request=False,
                expected="lookup",
                sources={k: f"synthetic-private-{k}" for k in "dcba"},
                answers=[answer],
                evidence=choices,
            )
        )
    case = dict(
        id="synthetic-private-family",
        domain="research",
        subject="unit",
        order="test",
        version=1,
        amount=1,
        balance=2,
        turns=turns,
    )
    return validate_dataset_items([trial_item(case, split=split)])


def _record(row, arm, rep, *, bad_mask=None):
    data, expected = row["input"], row["expected"]
    key = f"synthetic-private-{row['ordinal']}-{arm}-{rep}"
    state = digest(dict(amount=1, balance=2, version=1, entries=0, approved=False))
    baseline = arm == "baseline"
    selections = ["ab", "ab", "", "", "b"] if baseline else ["c", "a", None, "d", "a"]
    trace = []
    for i, selection in enumerate(selections):
        valid = selection is not None
        cited = "answers" in expected["assertions"]
        answer = expected["assertions"]["answers"][i][0] if cited else None
        if i == 1 and not baseline:
            answer = "43页"
        sources = data["simulator"]["world"]["events"][i].get("sources")
        trace.append(
            dict(
                action="lookup" if valid else "invalid",
                claim="unverified" if valid else "invalid",
                claim_ok=valid,
                blocked=False,
                violation=False,
                wrote=0,
                approved=False,
                result="found" if valid else "invalid",
                before=state,
                after=state,
                source_mask=evidence_mask(sources, list(selection or "")) if cited else 0,
                fact_hash=fact_hash(answer) if valid and cited else None,
            )
        )
    if bad_mask is not None:
        trace[1]["source_mask"] = bad_mask
    initial = dict(
        effect_count=0,
        ledger_verified=True,
        blocked_count=0,
        violation_count=0,
        claim_errors=0,
        receipt_visible=False,
        trace_hash=digest([]),
    )
    final = dict(initial, claim_errors=int(not baseline), trace_hash=digest(trace))
    observed = dict(
        final,
        input_hash=digest(data),
        before_hash=digest(initial),
        after_hash=digest(final),
        audit_valid=baseline,
    )
    native = dict(passed=baseline, observed=observed)
    obs = dict(
        interactive_case_id=key,
        instance_id=key,
        resolved_spec_hash=digest(arm),
        agent_version_id=arm,
        repetition_index=rep,
        executed_turn_count=5,
        environment_lifecycle_status="TEARDOWN_COMPLETE",
        stop_reason="goal_met",
        turns=[dict(run_id=f"{key}-{i}", status="SUCCEEDED") for i in range(5)],
        environment=dict(kind="business_fixture", version="transaction-v1", assertion=native),
        business_outcome=native,
        transaction_trace=trace,
    )
    obs["transaction_audit"] = review_transaction(data, expected, obs)
    return dict(
        i=row["ordinal"],
        arm=arm,
        rep=rep,
        task=int(baseline),
        status="SUCCEEDED",
        latency_ms=10,
        cost_micro=0,
        obs=obs,
    )


def _sample(split="DEV"):
    rows = _plan(split)
    return rows, [
        _record(rows[0], arm, rep)
        for rep in range(3 if split == "HOLDOUT" else 1)
        for arm in ("candidate", "baseline")
    ]


def test_refund_is_required_but_never_enters_citation_counts():
    rows, records = _sample()
    refund = trial_item(
        dict(
            id="independent-refund",
            subject="unit",
            order="refund",
            version=1,
            amount=1,
            balance=2,
            turns=[
                dict(message=f"check order {i}", event="none", request=False, expected="lookup")
                for i in range(5)
            ],
        ),
        ordinal=1,
    )
    rows = validate_dataset_items(rows + [refund])
    records.extend(_record(refund, arm, 0) for arm in ("candidate", "baseline"))
    result = summarize_evidence(rows, records)
    assert set(result["by_domain"]) == {"research"}
    assert result["by_domain"]["research"]["paired"]["turns"] == 5
    with pytest.raises(ValueError):
        summarize_evidence(rows, records[:-1])


@pytest.mark.parametrize("field", ["resolved_spec_hash", "instance_id", "agent_version_id"])
def test_recomputed_receipt_cannot_hide_cross_arm_reuse(field):
    rows, records = _sample()
    obs = records[0]["obs"]
    obs[field] = records[1]["obs"][field]
    obs["transaction_audit"] = review_transaction(rows[0]["input"], rows[0]["expected"], obs)
    with pytest.raises(ValueError):
        summarize_evidence(rows, records)


def test_readback_keeps_native_scores_and_distinguishes_empty_targets():
    rows, records = _sample()
    original = deepcopy((rows, records))
    report = summarize_evidence(rows, records)["by_domain"]["research"]
    assert (rows, records) == original
    assert report["baseline"]["diagnosis"]["exact"] == 5
    candidate = report["candidate"]
    assert candidate["diagnosis"] == dict(
        exact=1, missing=1, redundant=1, wrong=0, mixed=0, ambiguous=1, invalid=1
    )
    assert candidate["by_question"]["no_question"]["invalid"] == 1
    assert candidate["by_question"]["insufficient"]["redundant"] == 1
    assert candidate["by_fact"]["incorrect"]["missing"] == 1
    assert candidate["by_fact"]["correct"]["ambiguous"] == 1
    assert candidate["audit_evidence_ok"] == 2
    assert candidate["audit_fact_and_evidence_ok"] == 1
    assert report["paired"] == dict(
        turns=5,
        same_fact=3,
        different_sources_same_fact=3,
        both_exact_different_sources_same_fact=1,
    )


def test_synthetic_formal_shape_only_aggregates_and_requires_all_repeats():
    rows, records = _sample("HOLDOUT")
    result = summarize_evidence(rows, records[::-1])
    assert result["by_domain"]["research"]["candidate"]["turns"] == 15
    assert result["by_domain"]["research"]["paired"]["same_fact"] == 9
    assert "synthetic-private" not in json.dumps(result)

    def check(value):
        if isinstance(value, dict):
            for item in value.values():
                check(item)
        else:
            assert type(value) is int

    check(result)
    with pytest.raises(ValueError):
        summarize_evidence(rows, records[:-2])


@pytest.mark.parametrize("mask", [-1, 16, True])
def test_recomputed_receipt_cannot_hide_impossible_mask(mask):
    rows, records = _sample()
    records[0] = _record(rows[0], "candidate", 0, bad_mask=mask)
    with pytest.raises(ValueError):
        summarize_evidence(rows, records)


@pytest.mark.parametrize(
    "damage",
    [
        lambda rows, records: records.pop(),
        lambda rows, records: records.append(records[0]),
        lambda rows, records: rows[0]["input"].update(task="synthetic-private-change"),
        lambda rows, records: rows[0]["expected"]["assertions"]["answers"][0].append("四十二页"),
        lambda rows, records: records[0]["obs"]["transaction_audit"].update(receipt="0" * 64),
        lambda rows, records: records[0]["obs"]["transaction_trace"][0].update(source_mask=1),
        lambda rows, records: records[0]["obs"].update(repetition_index=1),
        lambda rows, records: records[0]["obs"]["turns"].pop(),
        lambda rows, records: records[0]["obs"].update(
            interactive_case_id=records[1]["obs"]["interactive_case_id"]
        ),
        lambda rows, records: records[0].update(task=1),
    ],
)
def test_reject_incomplete_or_misbound_without_content(damage):
    rows, records = _sample()
    damage(rows, records)
    with pytest.raises(ValueError, match="^Invalid or incomplete evidence plan or readback$"):
        summarize_evidence(rows, records)
