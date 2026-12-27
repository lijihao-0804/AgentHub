"""Exercise the final path gate with one synthetic, identity-sensitive index."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from packages.knowledge import chain_guarded
from packages.knowledge.chain_adaptive import select_adaptive
from packages.knowledge.chain_han import _Frozen
from tests.unit.test_chain_paths import Passage

QUESTION = "Who received the shipment at Maple Wharf?"


@pytest.fixture
def rows():
    # Only one shared identifier per edge, so adaptive keeps the direct four.
    return (
        Passage("Intake", "Shipment tagged NX81."),
        Passage("Maple Wharf (east)", "QA29 received by Mira."),
        Passage("Schedule", "Departures at noon."),
        Passage("Rates", "Payment pending."),
        Passage("Manifest", "NX81 transferred under LT50."),
        Passage("Dispatch", "LT50 relabelled QA29."),
        Passage("Supplement", '费用明细 "待核"\n' * 12),
    )


def _index(rows):
    return _Frozen({str(i): p for i, p in enumerate(rows)}, rows)


def _bytes(items):
    records = [dict(id=f"P{i:02}", title=p.title, body=p.body) for i, p in enumerate(items)]
    return len(json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def _assert_order(result, expected):
    assert isinstance(result, list)
    assert list(map(id, result)) == list(map(id, expected))


@pytest.mark.parametrize(
    "order",
    [
        pytest.param((0, 1, 2), id="too-short"),
        pytest.param((0, 1, 2, 3, 4), id="too-long"),
        pytest.param((0, 1, 2, 2), id="repeated-object"),
    ],
)
def test_invalid_order_raises(rows, monkeypatch, order):
    proposal = tuple(rows[i] for i in order)
    monkeypatch.setattr(chain_guarded, "reorder", Mock(return_value=proposal))
    with pytest.raises(ValueError, match="Unauthenticated evidence order"):
        chain_guarded.rank_guarded(QUESTION, _index(rows))


def test_equal_copy_outside_pool_is_rejected_before_anchor_fallback(rows, monkeypatch):
    clone = replace(rows[0])
    assert clone == rows[0] and clone is not rows[0]
    monkeypatch.setattr(chain_guarded, "reorder", Mock(return_value=(clone, *rows[1:4])))
    with pytest.raises(ValueError, match="Unauthenticated evidence order"):
        chain_guarded.rank_guarded(QUESTION, _index(rows))


@pytest.mark.parametrize(
    "order",
    [
        pytest.param((1, 0, 4, 5), id="moved-first"),
        pytest.param((2, 1, 4, 5), id="removed-first"),
        pytest.param((0, 2, 4, 5), id="removed-explicit-title"),
    ],
)
def test_anchor_violation_restores_entire_baseline(rows, monkeypatch, order):
    challenge = Mock(return_value=tuple(rows[i] for i in order))
    monkeypatch.setattr(chain_guarded, "reorder", challenge)
    _assert_order(chain_guarded.rank_guarded(QUESTION, _index(rows)), rows[:4])
    challenge.assert_called_once_with(QUESTION, rows, rows[:4])


@pytest.mark.parametrize("shortfall", [0, 1])
def test_utf8_budget_accepts_exact_fit_or_restores_four_whole_items(rows, monkeypatch, shortfall):
    proposal = (rows[0], rows[4], rows[1], rows[6])
    cap = _bytes(proposal) - shortfall
    assert _bytes(rows[:4]) < cap
    challenge = Mock(return_value=proposal)
    monkeypatch.setattr(chain_guarded, "reorder", challenge)
    result = chain_guarded.rank_guarded(QUESTION, _index(rows), max_bytes=cap)
    challenge.assert_called_once_with(QUESTION, rows, rows[:4])
    _assert_order(result, rows[:4] if shortfall else proposal)
    assert _bytes(result) <= cap


def test_real_path_replaces_two_distractors_and_keeps_named_destination(rows):
    index = _index(rows)
    origin = select_adaptive(QUESTION, index)
    assert origin.items == rows[:4]
    expected = (rows[0], rows[4], rows[5], rows[1])
    _assert_order(chain_guarded.rank_guarded(QUESTION, index), expected)


@pytest.mark.parametrize(
    ("question", "options"),
    [
        ("A shipment is pending.", {}),
        (QUESTION, {"limit": 3}),
        (QUESTION, {"max_hops": 3}),
        (QUESTION, {"max_bytes": 150}),
    ],
)
def test_ineligible_baseline_bypasses_challenger(rows, monkeypatch, question, options):
    index = _index(rows)
    expected = select_adaptive(question, index, **options).items
    challenge = Mock(side_effect=AssertionError("unexpected expansion"))
    monkeypatch.setattr(chain_guarded, "reorder", challenge)
    _assert_order(chain_guarded.rank_guarded(question, index, **options), expected)
    challenge.assert_not_called()
