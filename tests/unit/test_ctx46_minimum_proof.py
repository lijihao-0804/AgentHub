"""Proof reduction tests use no holdout or grader."""

from dataclasses import replace
from itertools import combinations, product
from unittest.mock import Mock

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx46_minimum_proof import bind, prune

SCOPE = Scope("tenant", "one", "thread", "test", "s1", b"synthetic")
ARGS = dict(scope=SCOPE, target="item", action="answer", conclusion="calculated")
MATERIAL = dict(
    routes=[["a", "b"], ["c"]], proofs={"e1": ["a"], "e2": ["b"], "e3": [], "e4": ["c"]}
)


def run(cited, *, data=None, scope=SCOPE, grant=lambda: True, **changed):
    snapshot = bind(**ARGS, **(data or MATERIAL))
    return prune(
        snapshot, **{**ARGS, "scope": scope, **changed}, cited=cited, still_authorized=grant
    )


def test_shortest_not_just_irredundant_and_no_invention():
    assert run(["e2", "e3", "e1", "e4"]) == ["e4"]
    assert run(["e2", "e3", "e1"]) == ["e2", "e1"]
    for refs in ([], ["e2"], ["e3"], ["e1", "e1", "e4"], ["e1", "e4", "hidden"], ["e4", 1]):
        assert run(refs) is None
    with pytest.raises(ValueError):
        bind(**{**ARGS, "action": "write"}, **MATERIAL)
    with pytest.raises(ValueError):
        bind(**ARGS, **{**MATERIAL, "proofs": {"e0": []}})
    many = {f"e{i}": ["a"] for i in range(1, 14)}
    assert run(list(many), data=dict(routes=[["a"]], proofs=many)) is None


@pytest.mark.parametrize("field", ["workspace", "actor", "thread", "snapshot", "run"])
def test_revision_invalidation_and_anonymous_errors(field):
    with pytest.raises(PermissionError, match="Invalid evidence scope"):
        run(["e4"], scope=replace(SCOPE, **{field: "different"}))


def test_tamper_stale_or_reused():
    for change in [dict(target="two"), dict(action="check"), dict(conclusion="claim")]:
        with pytest.raises(PermissionError):
            run(["e4"], **change)
    with pytest.raises(PermissionError):
        run(["e4"], grant=Mock(side_effect=[True, False]))
    snapshot = bind(**ARGS, **MATERIAL)
    with pytest.raises(PermissionError):
        prune(
            replace(snapshot, routes=(("a",),)), **ARGS, cited=["e1"], still_authorized=lambda: True
        )


def test_exhaustive_against_small_direct_oracle():
    options = [[], ["a"], ["b"], ["a", "b"], ["c"]]
    triples = 0
    for group in product(options, repeat=3):
        proofs = {f"e{n + 1}": g for n, g in enumerate(group)}
        data = dict(routes=MATERIAL["routes"], proofs=proofs)
        for length in range(1, 4):
            for subset in combinations(proofs, length):
                possible = []
                for count in range(1, len(subset) + 1):
                    for choice in combinations(subset, count):
                        slots = set().union(*(proofs[k] for k in choice))
                        if {"a", "b"} <= slots or "c" in slots:
                            possible.append(list(choice))
                assert run(list(subset), data=data) == (possible[0] if possible else None)
                triples += 1
    assert triples == 875
