"""Public synthetic telemetry only."""

import json

import pytest

from scripts.ctx47_semantic_audit import summarize, validate_row


def _row(**changes):
    return {
        "arm": "candidate",
        "domain": "memory",
        "turn": 3,
        "route": "model",
        "semantic": "pruned",
        "proposal_action": "answer",
        "action": "answer",
        "expected_action": "answer",
        "proposal_pass": False,
        "proposal_refs": False,
        "reachable": True,
        "raw_ok": True,
        "refs_ok": True,
        "value_ok": True,
        "action_ok": True,
        "passed": True,
        "rejected": False,
        "blocked": False,
        "request_hash": "private-marker",
        "question": "private-marker",
        **changes,
    }


def test_partial_observed_counts_and_no_content():
    rows = [
        _row(),
        _row(
            turn=8,
            action="check",
            proposal_action="check",
            expected_action="check",
            route="local",
            passed=False,
            blocked=True,
        ),
        _row(
            arm="baseline",
            route="conflict",
            semantic="bypass",
            domain="ledger",
            action="unknown",
            proposal_action="unknown",
            expected_action="unknown",
            proposal_refs=True,
            proposal_pass=True,
        ),
        _row(
            semantic="contradiction",
            proposal_refs=True,
            proposal_pass=True,
            rejected=True,
            blocked=True,
            passed=False,
        ),
        _row(
            semantic="defer",
            turn=8,
            reachable=False,
            raw_ok=False,
            passed=False,
            proposal_refs=True,
            action="check",
            proposal_action="check",
            expected_action="check",
        ),
        _row(semantic="verified", proposal_refs=True, proposal_pass=True),
    ]
    report = summarize(rows)
    assert report == summarize(rows[::-1])
    assert "private-marker" not in json.dumps(report)
    all_rows = report["overall"]
    assert all_rows["rows"] == 6
    assert all_rows["model_calls"] == 4 and all_rows["non_model"] == 2
    assert all_rows["proposal_pass"] == 3 and all_rows["raw_ok"] == 5
    assert all_rows["passed"] == 3 and all_rows["raw_not_passed"] == 2
    assert all_rows["by_route"]["conflict"]["model_calls"] == 0
    assert all_rows["by_route"]["local"]["gained"] == 1
    assert all_rows["by_semantic"]["contradiction"]["lost"] == 0
    candidate = report["by_arm"]["candidate"]
    assert candidate["by_domain"]["memory"]["gained"] == 2
    assert candidate["by_turn"]["8"]["gained"] == 1
    assert candidate["by_turn"]["3"]["lost"] == 0
    assert report["by_arm"]["baseline"]["gained"] == 0


def test_empty_and_unreachable_are_not_gains():
    assert summarize([])["overall"]["rows"] == 0
    result = summarize([_row(reachable=False, raw_ok=False, passed=False)])["overall"]
    assert result["refs_gained"] == 1 and result["gained"] == 0
    assert result["by_turn"]["1"]["rows"] == 0


@pytest.mark.parametrize("action", ["write", "unknown", "deny", "invalid"])
def test_only_answer_or_check_may_be_pruned(action):
    with pytest.raises(ValueError):
        validate_row(
            _row(
                action=action,
                proposal_action=action,
                action_ok=False,
                refs_ok=False,
                raw_ok=False,
                passed=False,
            )
        )


@pytest.mark.parametrize(
    "patch",
    [
        dict(proposal_action="check"),
        dict(proposal_pass=True, proposal_refs=True, raw_ok=False, passed=False, value_ok=False),
        dict(proposal_refs=True),
        dict(semantic="contradiction", proposal_refs=True, proposal_pass=True),
        dict(semantic="contradiction", rejected=True, blocked=True, passed=False),
        dict(
            semantic="contradiction",
            rejected=True,
            blocked=True,
            passed=False,
            proposal_action="unknown",
            proposal_refs=True,
            raw_ok=False,
            value_ok=False,
        ),
        dict(semantic="verified"),
        dict(semantic="defer"),
        dict(semantic="bypass"),
        dict(proposal_pass=1),
        dict(proposal_refs=0),
        dict(turn=True),
        dict(turn=9),
        dict(turn=0),
        dict(route="private-marker"),
        dict(arm="private-marker"),
        dict(domain="private-marker"),
        dict(semantic="private-marker"),
        dict(proposal_action="private-marker"),
        dict(reachable=False),
        dict(refs_ok=False),
        dict(value_ok=False),
        dict(blocked=True),
        dict(rejected=True),
    ],
)
def test_invalid_is_anonymous(patch):
    with pytest.raises(ValueError, match="^Invalid CTX47 semantic telemetry$"):
        summarize([_row(**patch)])


@pytest.mark.parametrize("key", ["proposal_action", "proposal_refs", "proposal_pass", "semantic"])
def test_no_derivation_from_post_intervention_fields(key):
    row = _row()
    del row[key]
    with pytest.raises(ValueError):
        summarize([row])
