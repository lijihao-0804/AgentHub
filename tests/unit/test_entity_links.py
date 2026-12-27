"""Synthetic, offline contracts for the opt-in entity linker."""

import json
from dataclasses import dataclass, replace

import pytest

from benchmarks.public_rag.entity_links import _words, select


@dataclass(frozen=True)
class Passage:
    key: str
    title: str
    body: str


def _pool(chain):
    anchor, *rest = [Passage(str(i), *item) for i, item in enumerate(chain)]
    noise = [
        Passage(str(i + 4), word, "background")
        for i, word in enumerate(("notes", "draft", "appendix", "summary"))
    ]
    return [anchor, *noise, *rest]


def test_identifier_boundaries_are_not_name_evidence():
    capitals = set()
    assert _words("readMessage parseRecord", capitals) == _words("read_message parse_record", set())
    assert not capitals
    assert _words("Jules Winters", capitals) == ["jules", "winters"]
    assert capitals == {"jules", "winters"}


@pytest.mark.parametrize(
    ("question", "chain"),
    [
        (
            "where did the publisher of atlas relocate?",
            [
                ("atlas", "edited by jules winters"),
                ("jules winters", "member of cobalt guild"),
                ("cobalt guild", "contract with river press"),
                ("river press", "relocated to bristol"),
            ],
        ),
        (
            "星河的作者在哪座城市定居？",
            [
                ("星河", "由章小青创作"),
                ("章小青", "供职于青松书局"),
                ("青松书局", "隶属南风集团"),
                ("南风集团", "总部在山城"),
            ],
        ),
        (
            "where does ingest_batch write?",
            [
                ("ingestBatch", "return makeRecord()"),
                ("make_record", "return lookupStore()"),
                ("lookup_store", "return openArchive()"),
                ("open_archive", "return filesystem"),
            ],
        ),
    ],
)
def test_chain_across_three_bridges(question, chain):
    pool = _pool(chain)
    result = select(question, pool, pool[:4])
    assert result[0] is pool[0]
    assert set(result) == {pool[0], *pool[-3:]}
    renamed = [replace(p, key=str(500 - i)) for i, p in enumerate(pool)]
    other = select(question, renamed[::-1], renamed[:4])
    assert [p.body for p in result] == [p.body for p in other]


@pytest.fixture
def rows():
    return _pool([("atlas", "written by jules winters"), ("jules winters", "bristol")])


def test_whole_records_only(rows):
    rows[-1] = replace(rows[-1], body='城"\n' * 700)
    result = select("who wrote atlas?", rows, rows[:4])
    assert rows[-1] not in result
    records = [dict(id=f"P{i:02d}", title=p.title, body=p.body) for i, p in enumerate(result)]
    assert len(json.dumps(records, separators=(",", ":"), ensure_ascii=False).encode()) <= 4000


def test_admits_exact_byte_boundary_and_preserves_anchor(rows):
    anchor = replace(rows[0], body='城"\n')
    payload = [{"id": "P00", "title": anchor.title, "body": anchor.body}]
    size = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    rows[0] = replace(anchor, body=anchor.body + "x" * (4000 - size))
    assert select("atlas", rows, rows[:1]) == rows[:1]
    rows[0] = replace(rows[0], body=rows[0].body + "!")
    with pytest.raises(ValueError):
        select("atlas", rows, rows[:1])


def test_shared_boilerplate_does_not_hide_accented_link(rows):
    rows[0] = replace(rows[0], body="written by júles winters")
    rows.append(Passage("extra", "summary notes", "appendix"))
    pool = [replace(p, body="release " + p.body) for p in rows]
    chosen = select("atlas author", pool, pool[:4])
    assert pool[-2] in chosen
    assert all(any(p is item for item in pool) for p in chosen)


def test_no_unsourced_or_ambiguous_selection(rows):
    assert select("atlas", rows, []) == []
    assert select("??", rows, rows[:4]) == rows[:4]
    assert select("谁创作了星河？", rows, rows[:4]) == rows[:4]
    assert select("atlas", [*rows, replace(rows[-1], key="dup")], rows[:4]) == rows[:4]
    assert select("atlas", [*rows, Passage("big", "", "x" * 65536)], rows[:4]) == rows[:4]


def test_reject_invalid_inputs(rows):
    for base in ([replace(rows[0])], [rows[0]] * 2, rows[:5]):
        with pytest.raises(ValueError):
            select("atlas", rows, base)
    with pytest.raises(ValueError):
        select("atlas", [*rows, replace(rows[0], body="other")], rows[:4])
    with pytest.raises(ValueError):
        select("atlas", rows, rows[:4], cap=5000)
    with pytest.raises(ValueError):
        select("atlas", rows, rows[:4], limit=5)
    with pytest.raises(ValueError):
        select("x" * 4097, rows, rows[:4])
    rows[0] = replace(rows[0], body="城" * 1400)
    with pytest.raises(ValueError):
        select("atlas", rows, rows[:1])
