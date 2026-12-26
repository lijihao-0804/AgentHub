"""Synthetic structural controls for paired delivery."""

import json
from copy import deepcopy

import pytest

from scripts.ctx49_coverage import audit


def _cases(domain="demo", second="unknown"):
    pair = []
    for side, action in (("a", "answer"), ("b", second)):
        events = [dict(id=f"e{i}", kind="source", text=f"模拟记录{i}") for i in range(1, 7)]
        events[0]["text"] += side
        pair.append(
            dict(
                domain=domain,
                family=domain + "-private",
                side=side,
                object="private",
                question="模拟问题",
                authority=False,
                receipt="clear",
                events=events,
                gold=dict(
                    action=action,
                    reason="private",
                    values=["private"] if side == "a" else [],
                    groups=[["e1", "e2"], ["e2", "e3", "e4"]],
                    forbidden=["e5"],
                ),
            )
        )
    return pair


def test_paired_transitions_not_net_and_no_payload():
    cases = _cases() + _cases("another", "deny")
    before = [["e1", "e3", "e4"], ["e1", "e2"], ["e1", "e2"], []]
    after = [["e2", "e3", "e4", "e5"], ["e2", "e6"], ["e2", "e1"], ["e5"]]
    original = deepcopy((cases, before, after))
    result = audit(cases, before, after)
    assert original == (cases, before, after)
    total = result["overall"]
    assert total["questions"] == total["changed"] == 4
    assert total["complete_before"] == total["complete_after"] == 2
    assert total["gained"] == total["lost"] == total["reordered_only"] == 1
    assert total["complete_delta"] == 0
    assert total["added"] == 4 and total["removed"] == total["delivered_delta"] == 2
    assert total["added_supporting"] == total["added_other"] == 1
    assert total["added_forbidden"] == total["added_forbidden_questions"] == 2
    assert total["gained_with_added_forbidden"] == 1
    assert total["added_without_support_questions"] == 2
    assert result["unanswerable"]["questions"] == result["unanswerable"]["lost"] == 1
    assert result["unanswerable"]["complete_delta"] == -1
    assert result["by_domain"]["demo"]["gained"] == 1
    for key, value in total.items():
        assert sum(row[key] for row in result["by_domain"].values()) == value
    serialized = json.dumps(result, ensure_ascii=False)
    assert all(token not in serialized for token in ("private", "模拟", "e1", "e5"))


def test_shared_member_counted_once_and_alternative_swap_preserves_coverage():
    result = audit(_cases(second="deny"), [["e1", "e2"], []], [["e2", "e3", "e4"], []])
    total = result["overall"]
    assert total["after_supporting"] == 3
    assert total["gained"] == total["lost"] == 0
    assert total["complete_after"] == total["changed"] == 1
    assert result["unanswerable"] == dict.fromkeys(total, 0)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        [[], [], []],
        ([], []),
        [[], "e1"],
        [[], ("e1",)],
        [[], ["e1", "e1"]],
        [[], ["e7"]],
        [[], [True]],
        [[], [[]]],
    ],
)
def test_invalid_projection_rejected_on_either_side(bad):
    good = [[], []]
    for args in ((bad, good), (good, bad)):
        with pytest.raises(ValueError):
            audit(_cases(), *args)


@pytest.mark.parametrize("extra", [[], ["e7"], ["e5"], ["e2", "e1"], ["e1"], ["e1", "e2", "e6"]])
def test_invalid_alternative(extra):
    cases = _cases()
    cases[1]["gold"]["groups"].append(extra)
    with pytest.raises(ValueError):
        audit(cases, [[], []], [[], []])


def test_incomplete_or_repeated_family_rejected():
    pair = _cases()
    for cases in ([], pair[:1], pair + pair):
        with pytest.raises(ValueError):
            audit(cases, [[] for _ in cases], [[] for _ in cases])


def test_all_subsets_against_complement_and_reverse():
    cases = _cases()
    ids = [event["id"] for event in cases[0]["events"]]
    # Each bit represents an original event. The two proofs use bits 0,1
    # or bits 1,2,3. Check every partial proof including mixed fragments.
    for mask in range(64):
        left = [[x for i, x in enumerate(ids) if mask & (1 << i)], []]
        right = [[x for x in ids if x not in left[0]], []]
        forward = audit(cases, left, right)["overall"]
        reverse = audit(cases, right, left)["overall"]
        assert forward["complete_before"] == int(mask & 3 == 3 or mask & 14 == 14)
        assert forward["gained"] == reverse["lost"]
        assert forward["complete_delta"] == -reverse["complete_delta"]
        assert forward["delivered_delta"] == -reverse["delivered_delta"]
        for prefix in ("before", "after", "added", "removed"):
            assert forward[prefix] == sum(
                forward[f"{prefix}_{kind}"] for kind in ("supporting", "forbidden", "other")
            )
        for kind in ("supporting", "forbidden", "other"):
            assert forward[f"added_{kind}"] == reverse[f"removed_{kind}"]
