"""Hermetic checks for the optional selector."""

import json
from dataclasses import dataclass, replace

import pytest

from benchmarks.public_rag.night_reader_robust import select


@dataclass(frozen=True)
class Passage:
    key: str
    title: str
    body: str


@pytest.fixture
def pool():
    return [
        Passage("a", "Atlas", "A book by Jules Winters."),
        Passage("b", "City", "Daniel works on civic design."),
        Passage("c", "Press", "Daniel prints many releases."),
        Passage("d", "Review", "Daniel reviewed books."),
        Passage("e", "Jules Winters", "Jules Winters was born in Bristol."),
        Passage("f", "Daniel Fisher", "Daniel publishes books."),
        Passage("g", "Daniel Green", "Daniel also reviews fiction."),
        Passage("h", "Daniel Town", "Daniel lived here."),
        Passage("i", "Daniel Oxford", "Daniel works here."),
    ]


QUERY = "Where was the author of Atlas born?"


def test_anchor_and_rare_title(pool):
    chosen = select(QUERY, pool, pool[:4])
    assert chosen[0] is pool[0]
    assert pool[4] in chosen
    assert len(chosen) == 4
    assert all(any(p is x for x in pool) for p in chosen)


def test_order_and_identity_permutation(pool):
    before = select(QUERY, pool, pool[:4])
    swapped = [replace(p, key=str(100 - i)) for i, p in enumerate(pool)]
    after = select(QUERY, swapped[::-1], swapped[:4])
    assert [(p.title, p.body) for p in before] == [(p.title, p.body) for p in after]


def test_whole_record_utf8_cap(pool):
    pool[4] = replace(pool[4], body='Jules Winters "Bristol"\n' + "城" * 1350)
    selected = select(QUERY, pool, pool[:4])
    assert pool[4] not in selected
    payload = [
        {"id": f"P{i:02d}", "title": p.title, "body": p.body} for i, p in enumerate(selected)
    ]
    assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) <= 4000


@pytest.mark.parametrize("query", ["", "??", "哪里是他的出生地？"])
def test_no_usable_query(pool, query):
    assert select(query, pool, pool[:4]) == pool[:4]


def test_no_fabricated_anchor(pool):
    assert select(QUERY, pool, []) == []
    with pytest.raises(ValueError):
        select(QUERY, pool, [replace(pool[0])])
    with pytest.raises(ValueError):
        select(QUERY, pool, [pool[0], pool[0]])
    with pytest.raises(ValueError):
        select(QUERY, pool + [replace(pool[0], title="Other")], pool[:4])


def test_no_budget_relaxation(pool):
    with pytest.raises(ValueError):
        select(QUERY, pool, pool[:4], cap=5000)
    with pytest.raises(ValueError):
        select(QUERY, pool, pool[:5])
    pool[0] = replace(pool[0], body="中" * 1500)
    with pytest.raises(ValueError):
        select(QUERY, pool, pool[:1])


def test_fallback_duplicate_content(pool):
    pool.append(replace(pool[-1], key="other"))
    assert select(QUERY, pool, pool[:4]) == pool[:4]


def test_group_partitions_never_split_connected_sources():
    from benchmarks.public_rag.night_retrieval_audit import partitions

    groups = [11, 42, 42, 8, 17, 11, 12]
    hops = [2, 3, 2, 4, 2, 3, 4]
    sides = partitions(groups, hops)
    assert set(sides) == {"dev", "val"}
    assert all(
        len({s for s, g in zip(sides, groups, strict=True) if g == key}) == 1 for key in groups
    )
    assert sides == partitions(groups[::-1], hops[::-1])[::-1]
    with pytest.raises(ValueError):
        partitions(groups, hops[:-1])
