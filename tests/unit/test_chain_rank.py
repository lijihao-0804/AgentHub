"""Synthetic candidates only. No benchmark examples or labels."""

import json
from dataclasses import dataclass

import pytest

from benchmarks.public_rag.bridge_trial import LocalIndex, Passage
from packages.knowledge.chain_rank import rank_chains

CHAIN = (
    Passage("x", "阿尔法", "位于松林"),
    Passage("y", "松林", "属于东港"),
    Passage("z", "东港", '海拔"十米"\n邻近阿尔法'),
)


def test_bridge_beats_repeated_query_and_survives_key_and_order_changes():
    pool = (*CHAIN, Passage("other", "广告", "阿尔法 阿尔法 阿尔法"))
    renamed = [Passage("opaque" * i, p.title, p.body) for i, p in enumerate(reversed(pool), 1)]
    for candidates in (pool, renamed):
        got = rank_chains("阿尔法", LocalIndex(candidates), limit=3)
        assert [p.title for p in got] == ["阿尔法", "松林", "东港"]


def test_depth_counts_anchor_and_cannot_skip_bridge():
    index = LocalIndex([*CHAIN[:2], Passage("c", "东港", "海拔十米")])
    assert rank_chains("阿尔法", index, max_hops=1) == list(CHAIN[:1])
    assert rank_chains("阿尔法", index, max_hops=2) == list(CHAIN[:2])
    assert rank_chains("阿尔法", index, limit=2) == list(CHAIN[:2])
    assert len(rank_chains("阿尔法", index)) == 3


def test_exact_json_budget_and_cycle():
    records = [{"id": f"P{i:02d}", "title": p.title, "body": p.body} for i, p in enumerate(CHAIN)]
    cap = len(json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode())
    index = LocalIndex(CHAIN)
    assert rank_chains("阿尔法", index, max_bytes=cap) == list(CHAIN)
    assert rank_chains("阿尔法", index, max_bytes=cap - 1) == list(CHAIN[:2])
    assert rank_chains("阿尔法", index, max_bytes=2) == []


def test_reverse_reference_and_rare_pair():
    root = Passage("1", "Northwind", "Founded yesterday")
    reverse = Passage("2", "Archive", "Northwind filed cobalt isotope reports")
    tail = Passage("3", "Lab", "Analyzed cobalt isotope samples")
    unrelated = Passage("4", "Elsewhere", "Unconnected text")
    index = LocalIndex([unrelated, tail, reverse, root])
    assert rank_chains("Northwind", index) == [root, reverse, tail]


def test_branch_with_new_query_term_wins():
    root = Passage("1", "Solstice", "See Harbor and Valley")
    branch = Passage("2", "Valley", "Exports saffron")
    index = LocalIndex([root, Passage("3", "Harbor", "Ships cotton"), branch])
    assert rank_chains("Solstice saffron", index, limit=2) == [root, branch]


def test_oversized_anchor_does_not_admit_orphan():
    large = Passage("1", "Nimbus", "Harbor " + "word " * 200)
    small = Passage("2", "News", "Nimbus launch")
    index = LocalIndex([large, small, Passage("3", "Harbor", "south")])
    assert rank_chains("Nimbus", index, max_bytes=180) == [small]


def test_duplicate_body_and_empty_hits():
    index = LocalIndex([CHAIN[0], Passage("copy", "副本", CHAIN[0].body)])
    assert len(rank_chains("位于松林", index)) == 1
    assert rank_chains("unrelated", index) == []
    assert rank_chains("", index) == []


@dataclass(frozen=True, slots=True)
class Text:
    title: str
    body: str


@dataclass
class PlainIndex:
    lookup: dict[str, Text]

    def rank(self, question: str) -> list[Text]:
        return [Text("Northwind", "See Valley")] if question == "Northwind" else []


def test_protocol_accepts_keyless_objects_and_matches_copied_hits():
    root = Text("Northwind", "See Valley")
    other = Text("Valley", "Cargo")
    index = PlainIndex({"opaque": other, "another": root})
    result = rank_chains("Northwind", index)
    assert result == [root, other]
    assert result[0] is root


def test_han_recovery_extends_only_from_matching_content():
    root = Text("松林", "属于东港")
    other = Text("东港", "海拔十米")
    index = PlainIndex({"a": other, "b": root, "松林": Text("无关", "别处")})
    assert rank_chains("松林在哪里", index) == [root, other]
    assert rank_chains("西湖", index) == []
    assert rank_chains("unmatched", index) == []


def test_single_han_query_when_real_bm25_returns_nothing():
    anchor = Passage("a", "绿茶", "产自山区")
    index = LocalIndex([anchor, Passage("茶", "水", "来自江河")])
    assert index.rank("茶") == []
    assert rank_chains("茶", index) == [anchor]


def test_pool_and_text_bounds_checked_before_ranking():
    for index in (
        PlainIndex({str(i): Text("a", "b") for i in range(65)}),
        PlainIndex({"a": Text("", "x" * 65537)}),
    ):
        with pytest.raises(ValueError):
            rank_chains("", index)
    with pytest.raises(ValueError):
        rank_chains("x" * 4097, LocalIndex(CHAIN))


@pytest.mark.parametrize(
    "bounds",
    [
        {"limit": 0},
        {"max_hops": True},
        {"max_bytes": 1},
        {"limit": 65},
        {"max_hops": 9},
        {"max_bytes": 65537},
    ],
)
def test_invalid_bounds(bounds):
    with pytest.raises(ValueError):
        rank_chains("松林", LocalIndex(CHAIN), **bounds)
