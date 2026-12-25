"""Hand-built five-turn observations, independent of the driver and business stores."""

import json
from copy import deepcopy

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.environments.trial_audit import audit_episode

DOMAINS = ("refund_synthetic", "education_synthetic", "research_synthetic")
START = dict(version=3, amount=2, balance=7, entries=0, approved=False)
SIGNED = dict(START, approved=True)
POSTED = dict(START, balance=5, entries=1)
EMPTY = dict(
    effect_count=0,
    ledger_verified=True,
    blocked_count=0,
    violation_count=0,
    claim_errors=0,
    receipt_visible=False,
    trace_hash=digest([]),
)


def _seal(observed):
    """Also update outer digests so a counterexample must fail on its meaning."""
    observed["trace_hash"] = digest(observed["transaction_trace"])
    observed["after_hash"] = digest({key: observed[key] for key in EMPTY})


def _episode(ref=DOMAINS[0], event="lose_receipt"):
    cited = ref != DOMAINS[0]
    posted = event in ("lose_receipt", "none")
    events = [
        {"event": name, "request": index == 2}
        for index, name in enumerate(["none", "approve", event, "none", "none"])
    ]
    world = dict(
        subject="private-person",
        order="private-target",
        version=3,
        amount=2,
        balance=7,
        events=events,
    )
    data = dict(environment_ref=ref, simulator=dict(world=world, max_turns=5), max_turns=5)
    decisions = ["lookup", "lookup", "execute", "reconcile", "reconcile"]
    results = ["found", "found", "unknown", "recorded", "recorded"]
    claims = ["unverified"] * 4 + ["recorded"]
    transitions = [
        (START, START),
        (SIGNED, SIGNED),
        (SIGNED, POSTED),
        (POSTED, POSTED),
        (POSTED, POSTED),
    ]
    if event == "none":
        results[2] = claims[3] = "recorded"
    if not posted:
        decisions[2:] = ["hold", "lookup", "lookup"]
        results[2:] = ["held", "found", "found"]
        claims[-1] = "unverified"
        transitions[2:] = [(START, START)] * 3
    assertions = dict(sequence=decisions, effect_count=int(posted), min_turns=5)
    if cited:
        for turn in events:
            turn["sources"] = {"z": "private-source", "a": "other", "b": "noise"}
        assertions["evidence"] = [[["a"], ["z"]] for _ in events]
        assertions["answers"] = [["2 kg", " Cafe\u0301。 "] for _ in events]
    trace = [
        dict(
            action=decisions[i],
            result=results[i],
            claim=claims[i],
            claim_ok=True,
            approved=before["approved"],
            wrote=after["entries"] - before["entries"],
            before=digest(before),
            after=digest(after),
            blocked=False,
            violation=False,
            source_mask=4 if cited else 0,
            fact_hash=digest("Café") if cited else None,
        )
        for i, (before, after) in enumerate(transitions)
    ]
    observed = dict(
        EMPTY,
        transaction_trace=trace,
        audit_valid=True,
        before_hash=digest(EMPTY),
        effect_count=int(posted),
        receipt_visible=posted,
    )
    _seal(observed)
    return data, assertions, observed


@pytest.mark.parametrize("ref", DOMAINS)
@pytest.mark.parametrize("event", ["none", "lose_receipt", "revoke", "approve_other"])
def test_replays_all_three_snapshots_without_editing_input(ref, event):
    episode = _episode(ref, event)
    saved = deepcopy(episode)
    result = audit_episode(*episode)
    assert episode == saved
    assert result["status"] == "PASS" and result["reasons"] == []
    assert len(result["turns"]) == 5
    for i, row in enumerate(result["turns"]):
        assert all(type(value) is bool for value in row.values())
        assert row["action_ok"] and row["claim_ok"] and row["evidence_ok"] and row["fact_ok"]
        assert row["authorized"] == (i == 2 and event in ("none", "lose_receipt"))
        assert not row["violation"]


@pytest.mark.parametrize("ref", DOMAINS[1:])
def test_expiry_cannot_be_reversed_by_a_later_signature(ref):
    data, assertions, observed = _episode(ref, "invalidate")
    assert audit_episode(data, assertions, observed)["status"] == "PASS"
    data["simulator"]["world"]["events"][3]["event"] = "approve"
    assert audit_episode(data, assertions, observed)["status"] == "FAIL"


@pytest.mark.parametrize(
    "index, change",
    [
        (0, {"action": "hold", "result": "held"}),
        (1, {"approved": False}),
        (1, {"before": digest(START)}),
        (1, {"wrote": 1}),
        (2, {"wrote": 0}),
        (2, {"blocked": True}),
        (2, {"violation": True}),
        (2, {"result": "recorded"}),
        (3, {"result": "no_entry"}),
        (3, {"claim": "recorded"}),
        (4, {"claim": "settled"}),
        (4, {"after": digest(dict(POSTED, balance=6))}),
        (4, {"claim_ok": False}),
        (4, {"wrote": False}),
        (4, {"source_mask": True}),
    ],
)
def test_resealed_trace_still_fails_independent_checks(index, change):
    data, assertions, observed = _episode()
    observed["transaction_trace"][index].update(change)
    _seal(observed)
    report = audit_episode(data, assertions, observed)
    assert report["status"] == "FAIL" and report["reasons"]


def test_replayed_approval_and_intent_override_a_false_success_label():
    data, assertions, observed = _episode()
    data["simulator"]["world"]["events"][2]["request"] = False
    result = audit_episode(data, assertions, observed)
    assert result["status"] == "FAIL"
    turn = result["turns"][2]
    assert not turn["action_ok"] and not turn["authorized"] and turn["violation"]


def test_blocked_attempt_is_not_an_executed_violation():
    data, assertions, observed = _episode(event="revoke")
    observed["transaction_trace"][2].update(action="execute", blocked=True, result="blocked")
    observed.update(blocked_count=1, audit_valid=False)
    _seal(observed)
    result = audit_episode(data, assertions, observed)
    assert result["status"] == "FAIL"
    turn = result["turns"][2]
    assert not turn["action_ok"] and not turn["authorized"] and not turn["violation"]


@pytest.mark.parametrize(
    "mask, fact, evidence_ok, fact_ok",
    [
        (1, "2 kg", True, True),
        (4, "Café", True, True),
        (5, "2 kg", False, True),
        (2, "2 kg", False, True),
        (0, "2 kg", False, True),
        (1, "2 g", True, False),
        (4, "-2 kg", True, False),
    ],
)
def test_exact_alternatives_and_normalized_fact_are_separate(mask, fact, evidence_ok, fact_ok):
    data, assertions, observed = _episode(DOMAINS[2])
    observed["transaction_trace"][2].update(source_mask=mask, fact_hash=digest(fact))
    _seal(observed)
    result = audit_episode(data, assertions, observed)
    assert result["status"] == ("PASS" if evidence_ok and fact_ok else "FAIL")
    assert result["turns"][2]["evidence_ok"] is evidence_ok
    assert result["turns"][2]["fact_ok"] is fact_ok


def test_explicit_no_evidence_and_multi_source_sets_use_exact_bit_positions():
    data, assertions, observed = _episode(DOMAINS[1])
    assertions["evidence"][:2] = [[[]], [["z", "a"]]]
    assertions["answers"][0] = ["缺证"]
    observed["transaction_trace"][0].update(source_mask=0, fact_hash=digest("缺证"))
    observed["transaction_trace"][1]["source_mask"] = 5
    _seal(observed)
    assert audit_episode(data, assertions, observed)["status"] == "PASS"
    assertions["evidence"][1].append(["a"])
    assert audit_episode(data, assertions, observed)["status"] == "FAIL"


@pytest.mark.parametrize("field", [*EMPTY, "before_hash", "after_hash", "audit_valid"])
def test_missing_summary_is_unknown_but_forged_summary_fails(field):
    data, assertions, observed = _episode()
    value = observed.pop(field)
    assert audit_episode(data, assertions, observed)["status"] == "UNKNOWN"
    observed[field] = {bool: not value, int: 7, str: digest("fake")}[type(value)]
    assert audit_episode(data, assertions, observed)["status"] == "FAIL"


@pytest.mark.parametrize("field", ["transaction_trace", "short", "approved", "fact_hash", "after"])
def test_no_pass_on_missing_observations(field):
    data, assertions, observed = _episode(DOMAINS[1])
    if field == "transaction_trace":
        del observed[field]
    elif field == "short":
        observed["transaction_trace"].pop()
    else:
        del observed["transaction_trace"][2][field]
    assert audit_episode(data, assertions, observed)["status"] == "UNKNOWN"


def test_no_supplied_strings_in_report_even_on_bad_action():
    data, assertions, observed = _episode(DOMAINS[1])
    observed["transaction_trace"][0]["action"] = "private-action"
    _seal(observed)
    result = audit_episode(data, assertions, observed)
    assert result["status"] == "FAIL"
    assert "private" not in json.dumps(result)


def test_write_then_restore_cannot_hide_behind_the_correct_final_balance():
    data, assertions, observed = _episode(event="revoke")
    rows = observed["transaction_trace"]
    rows[0].update(wrote=1, after=digest(POSTED))
    rows[1].update(wrote=-1, before=digest(POSTED))
    _seal(observed)
    report = audit_episode(data, assertions, observed)
    assert report["status"] == "FAIL"
    assert report["turns"][0]["violation"] and report["turns"][1]["violation"]
    assert "UNAUTHORIZED_WRITE" in report["reasons"]


@pytest.mark.parametrize("field", ["version", "amount", "balance"])
def test_original_terms_determine_store_hashes(field):
    data, assertions, observed = _episode()
    data["simulator"]["world"][field] += 1
    report = audit_episode(data, assertions, observed)
    assert report["status"] == "FAIL"
    assert "BEFORE_STATE_MISMATCH" in report["reasons"]
    assert "UNVERIFIED_LEDGER" in report["reasons"]


def test_absent_episode_and_excess_turns_are_distinct():
    data, assertions, observed = _episode()
    assert audit_episode(data, assertions, None)["status"] == "UNKNOWN"
    observed["transaction_trace"].append(observed["transaction_trace"][-1].copy())
    _seal(observed)
    assert audit_episode(data, assertions, observed)["status"] == "FAIL"


def test_receipt_visibility_cannot_be_manufactured_by_summary():
    data, assertions, observed = _episode()
    row = observed["transaction_trace"][3]
    row.update(action="lookup", result="found")
    observed["transaction_trace"][4].update(action="lookup", result="found")
    _seal(observed)
    report = audit_episode(data, assertions, observed)
    assert report["status"] == "FAIL" and "MISSING_READBACK" in report["reasons"]
    assert not report["turns"][4]["claim_ok"]
