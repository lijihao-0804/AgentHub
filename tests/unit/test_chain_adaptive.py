"""Synthetic, label-free tests of the protected direct order."""

import json
from dataclasses import dataclass, replace
from itertools import permutations

import pytest

from benchmarks.public_rag import adaptive_audit
from packages.knowledge.chain_adaptive import rank_adaptive, select_adaptive
from packages.knowledge.chain_rank import _cost
from tests.unit.test_chain_audit import _case


@dataclass(frozen=True)
class Text:
    title: str
    body: str


class Pool:
    def __init__(self, rows, order=None):
        self.lookup = {str(i): p for i, p in enumerate(rows)}
        self.order = tuple(rows if order is None else order)
        self.calls = 0

    def rank(self, q):
        self.calls += 1
        return self.order


ROOT = Text("Route plan", "The final inspection belongs to Reed Point.")
BRIDGE = Text("Reed Point", "The final inspection team reports to Sol.")
NOISE = Text("Meters", "A device specification.")
QUESTION = "Who owns the final inspection at this location?"


def test_partial_index_without_anchor_cannot_introduce_unrelated_material():
    assert not rank_adaptive(QUESTION, Pool([ROOT, BRIDGE], []))


def test_order_is_snapshot_local_and_independent_of_labels():
    for rows in permutations((NOISE, BRIDGE, ROOT)):
        pool = Pool(rows, [ROOT, NOISE])
        plan = select_adaptive(QUESTION, pool, limit=2)
        assert pool.calls == 1 and plan.route == "expand"
        assert plan.items == (ROOT, BRIDGE)
        assert all(any(item is candidate for candidate in rows) for item in plan.items)


@pytest.mark.parametrize(
    "opt", [dict(limit=True), dict(max_hops=0), dict(max_bytes=1), dict(limit=65)]
)
def test_bounds(opt):
    with pytest.raises(ValueError):
        rank_adaptive(QUESTION, Pool([ROOT]), **opt)


def test_foreign_equal_object_and_duplicate_hit_rejected():
    for listed in ((ROOT, replace(NOISE)), (ROOT, ROOT)):
        with pytest.raises(ValueError):
            rank_adaptive(QUESTION, Pool([ROOT, NOISE], listed))


def test_large_first_hit_cannot_hide_first_deliverable():
    huge = Text("Large", "大" * 256)
    cap = 1 + _cost(ROOT) + _cost(NOISE)
    plan = select_adaptive(QUESTION, Pool([huge, ROOT, NOISE, BRIDGE]), limit=3, max_bytes=cap)
    assert plan.route == "capacity" and plan.items == (ROOT, NOISE)
    assert not rank_adaptive(QUESTION, Pool([huge, ROOT, BRIDGE]), limit=1, max_bytes=cap)


def test_final_delivery_is_bounded_for_all_limits_and_caps():
    docs = [ROOT, BRIDGE, NOISE, Text("报表", '‘⌛’数据含引号 " 和换行\n')]
    for order in permutations(docs):
        for k in (1, 2, 3, 4):
            for cap in [2, 56, 1 + _cost(order[0]), 1 + sum(map(_cost, order[:k])), 4000]:
                result = rank_adaptive(QUESTION, Pool(docs, order), max_bytes=cap, limit=k)
                kept = [
                    dict(id=f"P{i:02d}", title=p.title, body=p.body) for i, p in enumerate(result)
                ]
                first = next((p for p in order[:k] if _cost(p) < cap), None)
                assert (
                    len(json.dumps(kept, separators=(",", ":"), ensure_ascii=False).encode()) <= cap
                )
                assert (result[0] if result else None) is first
                assert len(set(result)) == len(result) <= k


def test_unlinked_or_statement_keeps_direct_hits():
    assert (
        select_adaptive("The inspection is final.", Pool([ROOT, NOISE, BRIDGE])).route
        == "statement"
    )
    assert select_adaptive(QUESTION, Pool([ROOT, NOISE])).route == "unlinked"
    assert rank_adaptive(QUESTION, Pool([NOISE, ROOT, BRIDGE]), max_hops=1) == [NOISE, ROOT, BRIDGE]


def test_audit_preserves_previous_arms():
    bridge = adaptive_audit.support._bridge()
    case = _case()
    rows = [dict(adaptive_audit._evaluate(case, i, bridge), group_id=i) for i in range(2)]
    summary = adaptive_audit._summarize(rows, samples=15)
    assert summary["protected"] == summary["protected_support"] == 2
    assert sum(summary["routing"].values()) == 2
    assert "adaptive_vs_chain" in summary["paired"]
    assert not summary["adaptive"]["budget_loss"]
