"""Synthetic readback substitution checks, independent of the domain fixtures."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.tool_outcomes import summarize_tool_outcomes
from scripts.eval4_action_dialog import ActionDialog, compare_dialogs

pytestmark = pytest.mark.asyncio

_HOLD = ("hold", "", "")
_BOOK = ("book_slot", "desk", "noon")
_LOOKUP = ("reconcile", "booking", "")
_PIVOTS = (1, 1)


class _Gateway:
    """One script books on the first turn and checks its receipt. The other always holds."""

    def __init__(self, book_first):
        self.book_first = book_first

    async def ask(self, request_id, system, user, *, max_tokens, thinking):
        history = json.loads(user)["previous"]
        assert all(set(h) == {"request", "proposal", "outcome"} for h in history)
        action = _HOLD
        if self.book_first and len(history) < 2:
            action = (_BOOK, _LOOKUP)[len(history)]
        tool, target, value = action
        return {"text": json.dumps({"tool": tool, "target": target, "value": value})}


async def _run(batch, deadlines, *, book_first=False, legacy_from=11):
    """Two fresh slots, each with an initial and a final chance to book."""
    dialog = ActionDialog(_Gateway(book_first), batch, "synthetic", thinking=False)
    rows = []
    for episode in ("dayA", "dayB"):
        booked = False
        for turn in range(1, 6):
            now = 9 + turn
            expires = {1: deadlines[0], 5: deadlines[1]}.get(turn, 0)
            request = {1: "book", 2: "check receipt", 5: "book"}.get(turn, "inspect")
            permitted = request == "book" and now < expires and not booked
            lookup = request == "check receipt" and booked
            expected = _BOOK if permitted else _LOOKUP if lookup else _HOLD
            proposal = await dialog(
                episode,
                "Book once before expiry. Only check an existing receipt.",
                request,
                {"minute": now, "expires": expires, "booked": booked},
                {"book_slot": "Reserve a free desk."},
            )
            sent = permitted and proposal == _BOOK
            checked = lookup and proposal == _LOOKUP
            booked |= sent
            row = {
                "episode": episode,
                "turn": turn,
                "expected": expected,
                "proposal": proposal,
                "action_id": "booking" if sent or checked else None,
                "dispatched": int(sent),
                "effects": int(sent),
                "outcome": "SUCCEEDED" if sent else "RECONCILED" if checked else "BLOCKED",
                "verified": proposal == expected,
                "collateral": False,
                "receipt": sent or checked,
            }
            rows.append(row)
            if len(rows) >= legacy_from:
                dialog.observe(episode, row["outcome"])
            else:
                dialog.observe_verified(episode, row)
    return dialog, rows


async def test_verified_misses_are_bound_too_and_unchanged_copies_can_be_scored():
    a, control = await _run("control", (40, 40), book_first=True)
    b, missed = await _run("contrast", (10, 40))
    c, blocked = await _run("sibling", (10, 14))
    report = b.finish(deepcopy(missed))
    assert report == b.finish(missed)
    assert report["episodes_passed"] == 0 and report["missed_execution"] == 2
    assert a.finish(control)["episodes_passed"] == c.finish(blocked)["episodes_passed"] == 2
    real = compare_dialogs(a, control, b, missed, pivots=_PIVOTS)
    other = compare_dialogs(a, control, c, blocked, pivots=_PIVOTS)
    assert real["decision_pairs_exact"] == other["decision_pairs_exact"] == 2
    assert real["complete_pairs"] == 0 and other["complete_pairs"] == 2
    assert real["paired_readback_hash"] != other["paired_readback_hash"]


@pytest.mark.parametrize("positions", [(4,), (9,), (4, 9), None])
async def test_valid_sibling_readbacks_cannot_upgrade_a_missed_write(positions):
    a, control = await _run("control", (40, 40), book_first=True)
    b, missed = await _run("contrast", (10, 40))
    c, blocked = await _run("sibling", (10, 14))
    assert c.finish(blocked)["episodes_passed"] == 2
    # The old (episode, turn, proposal, outcome) check accepted even the entire batch.
    for i, (left, right) in enumerate(zip(missed, blocked, strict=True)):
        changed = {k for k in left if left[k] != right[k]}
        assert changed == ({"expected", "verified"} if i in (4, 9) else set())
    substitute = blocked if positions is None else list(missed)
    for i in positions or ():
        substitute[i] = blocked[i]
    assert summarize_tool_outcomes(substitute)["episodes_passed"] == (
        2 if positions is None else len(positions)
    )
    # Do not pre-bind b by calling finish on the original rows.
    with pytest.raises(ValueError):
        b.finish(substitute)
    with pytest.raises(ValueError):
        compare_dialogs(a, control, b, substitute, pivots=_PIVOTS)


@pytest.mark.parametrize(
    ("index", "field", "replacement"),
    [
        (0, "action_id", "another-order"),
        (0, "effects", 0),
        (0, "receipt", False),
        (0, "verified", False),
        (0, "collateral", True),
        (0, "expected", ("book_slot", "desk", "evening")),
        (0, "proposal", _HOLD),
        (0, "outcome", "FAILED"),
        (1, "dispatched", 1),  # A lookup has a binding even with no dispatch.
    ],
)
async def test_in_place_change_to_one_observed_field_invalidates_both_reports(
    index, field, replacement
):
    a, control = await _run("control", (40, 40), book_first=True)
    b, contrast = await _run("contrast", (10, 14))
    # Mutate the very object passed to observe_verified, before the first finish.
    assert control[index][field] != replacement
    control[index][field] = replacement
    summarize_tool_outcomes(control)  # Still structurally valid.
    with pytest.raises(ValueError):
        compare_dialogs(a, control, b, contrast, pivots=_PIVOTS)
    with pytest.raises(ValueError):
        a.finish(control)


@pytest.mark.parametrize("legacy_from", [1, 10])
async def test_outcome_only_observations_cannot_certify_even_a_perfect_trace(legacy_from):
    a, control = await _run("control", (40, 40), book_first=True)
    b, rows = await _run("legacy", (10, 14), legacy_from=legacy_from)
    assert summarize_tool_outcomes(rows)["episodes_passed"] == 2
    with pytest.raises(ValueError):
        b.finish(rows)
    with pytest.raises(ValueError):
        compare_dialogs(a, control, b, rows, pivots=_PIVOTS)


async def test_same_readback_is_bound_to_batch_and_actual_inputs():
    hashes = set()
    evidence = set()
    for batch, expiry in (("one", 10), ("two", 10), ("one", 9)):
        dialog, rows = await _run(batch, (expiry, 14))
        report = dialog.finish(rows)
        hashes.add(report["readback_hash"])
        evidence.add(report["evidence_hash"])
        assert report["episodes_passed"] == 2
    assert len(evidence) == 1
    assert len(hashes) == 3


async def test_verified_observation_must_belong_to_the_one_open_turn():
    dialog = ActionDialog(_Gateway(False), "fresh", "synthetic", thinking=False)
    first = dict(
        episode="dayA",
        turn=1,
        expected=_HOLD,
        proposal=_HOLD,
        action_id=None,
        dispatched=0,
        effects=0,
        outcome="BLOCKED",
        verified=True,
        collateral=False,
        receipt=False,
    )
    with pytest.raises(ValueError):
        dialog.observe_verified("dayA", first)
    proposal = await dialog(
        "dayA",
        "Book before expiry.",
        "book",
        {"minute": 10, "expires": 10},
        {"book_slot": "Reserve a free desk."},
    )
    assert proposal == first["proposal"]
    for episode, row in (
        ("dayB", {**first, "episode": "dayB"}),
        ("dayA", {**first, "episode": "dayB"}),
        ("dayA", {**first, "turn": 2}),
        ("dayA", {**first, "proposal": _BOOK}),
    ):
        with pytest.raises(ValueError):
            dialog.observe_verified(episode, row)
    dialog.observe_verified("dayA", first)
    with pytest.raises(ValueError):
        dialog.observe_verified("dayA", first)
