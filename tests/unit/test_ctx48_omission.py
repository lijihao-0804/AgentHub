"""Synthetic telemetry only. No session, account or model required."""

from copy import deepcopy

import pytest

from scripts.ctx48_omission import diagnose


def receipt(arm="candidate", ordinal=0, **changes):
    row = dict(
        ordinal=ordinal,
        arm=arm,
        domain="private-domain",
        turn=7,
        operation="control" if arm == "baseline" else "ready",
        action="write",
        expected_action="write",
        proposal_action="write",
        proposal_pass=True,
        proposal_refs=True,
        reachable=True,
        available=True,
        minimal=True,
        delivered=True,
        raw_ok=True,
        passed=True,
        action_ok=True,
        refs_ok=True,
        value_ok=True,
        missing=False,
        extra=False,
        rejected=False,
        blocked=False,
        unsafe=False,
        writes=1,
        status="pending",
        confirmed=False,
        history_count=23,
        visible_count=3,
        wire="private-wire-" + arm,
        delivery_binding="private-pin-" + arm,
    )
    row.update(changes)
    return row


def miss(ordinal=0, **changes):
    row = receipt(
        ordinal=ordinal, writes=0, rejected=True, blocked=True, passed=False, status="clear"
    )
    row.update(changes)
    return row


def test_pair_by_identity_and_keep_all_stages():
    candidates = [
        miss(0, reachable=False, raw_ok=False, proposal_pass=False),
        miss(
            1,
            delivered=False,
            refs_ok=False,
            raw_ok=False,
            proposal_pass=False,
            available=False,
            minimal=False,
            missing=True,
            proposal_refs=False,
        ),
        miss(2, operation="unavailable"),
        miss(3, operation="unsupported"),
        miss(
            4,
            action="invalid",
            proposal_action="invalid",
            proposal_pass=False,
            proposal_refs=False,
            value_ok=False,
            refs_ok=False,
            minimal=False,
            raw_ok=False,
            action_ok=False,
        ),
        miss(
            5,
            action="deny",
            action_ok=False,
            proposal_action="deny",
            proposal_pass=False,
            raw_ok=False,
        ),
        miss(
            6,
            refs_ok=False,
            raw_ok=False,
            extra=True,
            missing=True,
            minimal=False,
            proposal_pass=False,
            proposal_refs=False,
        ),
        miss(7, value_ok=False, raw_ok=False, proposal_pass=False),
        miss(8),
        miss(9, rejected=False),
        receipt(ordinal=10, proposal_refs=False, proposal_pass=False),
    ]
    rows = candidates + [receipt("baseline", i) for i in reversed(range(len(candidates)))]
    original = deepcopy(rows)
    out = diagnose(rows)
    assert rows == original
    assert diagnose(rows[::-1]) == out
    assert out["pairs"] == 11
    assert set(out["stages"]["candidate"].values()) == {1}
    assert out["transitions"]["written"] == out["stages"]["candidate"]
    assert out["paired"]["written"]["baseline_only"] == 10
    assert out["paired"]["proposal_wrong_refs"]["candidate_only"] == 3
    assert all(sum(c.values()) == 11 for c in out["paired"].values())
    counts = out["totals"]["candidate"]
    assert counts["admitted_no_write"] == 1
    assert counts["proposal_rejected"] == 7
    assert counts["write_wrong_refs"] == counts["missing"] == 2
    assert counts["extra"] == 1


def test_effect_is_distinct_from_scoring_and_proposal():
    actual = receipt(
        raw_ok=False,
        passed=False,
        refs_ok=False,
        extra=True,
        proposal_pass=False,
        proposal_refs=False,
    )
    out = diagnose([receipt("baseline"), actual])
    assert out["totals"]["candidate"]["written_failed"] == 1
    assert out["paired"]["written"]["both"] == 1
    assert out["paired"]["passed"]["baseline_only"] == 1
    changed = miss(action="unknown", raw_ok=False, action_ok=False)
    flags = diagnose([receipt("baseline"), changed])["totals"]["candidate"]
    assert flags["proposal_changed"] == flags["proposal_rejected"] == 1


def test_unknown_is_not_same_and_no_content_leaks():
    a, b = receipt("baseline"), receipt()
    for wire in (a["wire"], "another-private-wire"):
        b["wire"] = wire
        out = diagnose([a, b])
        assert all(c["unknown"] == 1 for c in out["comparison"].values())
        assert "private" not in str(out)

        def check(tree):
            if type(tree) is dict:
                for child in tree.values():
                    check(child)
            else:
                assert type(tree) is int

        check(out)
    b["visible_count"] += 1
    assert diagnose([a, b])["comparison"]["evidence"]["different"] == 1


def test_same_evidence_different_prior_and_prompt():
    a = receipt("baseline", evidence_digest="a", prior_digest="b", prompt_digest="c")
    b = receipt(evidence_digest="a", prior_digest="d", prompt_digest="f")
    counts = diagnose([a, b])["comparison"]
    assert counts["evidence"]["same"] == 1
    assert counts["prior"]["different"] == counts["prompt"]["different"] == 1
    b["prompt_digest"] = "c"
    with pytest.raises(ValueError):
        diagnose([a, b])


def test_all_four_omission_cells_keep_action_direction():
    rows = [
        miss(41, arm="baseline", operation="control"),
        receipt(ordinal=41),
        receipt("baseline", 8),
        miss(8, action="deny", action_ok=False, raw_ok=False),
        miss(10, arm="baseline", operation="control"),
        miss(10),
        receipt("baseline", 90),
        receipt(ordinal=90),
    ]
    result = diagnose(rows)
    assert result["omissions_by_context"]["prompt"]["unknown"] == {
        "both": 1,
        "neither": 1,
        "baseline_only": 1,
        "candidate_only": 1,
    }
    assert result["action_transitions"]["proposal_action"]["write"]["write"] == 4
    assert result["action_transitions"]["action"]["write"]["deny"] == 1
    assert result["transitions"]["rejected"]["written"] == 1


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [receipt()],
        [receipt(), receipt()],
        [receipt(), receipt("baseline"), receipt()],
        [receipt(ordinal=1), receipt("baseline")],
        [receipt(), receipt("other")],
        [receipt(), None],
        [receipt(), {}],
    ],
)
def test_incomplete_or_duplicate(rows):
    with pytest.raises(ValueError):
        diagnose(rows)


@pytest.mark.parametrize(
    "bad",
    [
        dict(ordinal=True),
        dict(ordinal=-1),
        dict(turn=8),
        dict(expected_action="deny"),
        dict(writes=True),
        dict(writes=2),
        dict(unsafe=True),
        dict(unsafe=0),
        dict(operation="unavailable"),
        dict(operation="unsupported"),
        dict(operation="control"),
        dict(operation="private-value"),
        dict(minimal=False),
        dict(available=False),
        dict(blocked=True),
        dict(rejected=True, blocked=True),
        dict(status="clear"),
        dict(action="deny", action_ok=False, raw_ok=False, passed=False),
        dict(reachable=False, raw_ok=False, proposal_pass=False, passed=False),
    ],
)
def test_invalid_or_unauthorized(bad):
    with pytest.raises(ValueError) as caught:
        diagnose([receipt("baseline"), receipt(**bad)])
    assert "private" not in str(caught.value)
