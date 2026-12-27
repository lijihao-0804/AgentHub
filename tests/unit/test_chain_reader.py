import json
from types import SimpleNamespace

import pytest

from benchmarks.public_rag.chain_reader import render, sample, score

VISIBLE = {"P00": "X", "P02": "Z"}
GOLD = {"X", "Z"}


def reply(a="The Europa", ids=("P00", "P02"), missing=False):
    return json.dumps(dict(answer=a, unanswerable=missing, cited_chunk_ids=list(ids)))


def mark(raw, visible=VISIBLE):
    return score(raw, visible, GOLD, ["Europa", "Jupiter II"], zh=False)


def test_aliases_and_minimum_set():
    assert mark(reply(a="Jupiter II"))["joint"] == 1
    assert mark(reply(ids=("P02", "P00")))["joint"] == 1
    got = mark(reply(ids=("P00",)))
    assert got["joint"] == 0 and got["miscited_when_exact"] == 1 and got["answer_em"] == 1
    assert mark(reply(ids=("P00", "P02", "P01")), {**VISIBLE, "P01": "Y"})["joint"] == 0
    assert mark(reply(a="Mars"))["wrong_when_complete"] == 1


@pytest.mark.parametrize(
    "raw",
    [
        reply(ids=("P01",)),
        reply(ids=("P00", "P00")),
        reply(missing=True),
        "",
        "{}",
        '{"answer":"abc",' + reply()[1:],
    ],
)
def test_invalid(raw):
    result = mark(raw)
    assert result["valid"] == result["answer_em"] == result["joint"] == result["abstained"] == 0


def test_unsupported_and_abstained_are_different():
    assert mark(reply(ids=("P00",)), {"P00": "X"})["answered_incomplete"] == 1
    got = mark(reply("", (), True), {})
    assert got["valid"] == got["abstained"] == 1 and got["joint"] == got["answered_incomplete"] == 0
    assert score(reply("第２号"), VISIBLE, GOLD, ["第2号"], zh=True)["joint"] == 1
    with pytest.raises(ValueError):
        mark(reply(), {"P00": "X", "P02": "X"})


@pytest.mark.parametrize("arm", ["bm25", "adaptive"])
def test_position_is_bound_before_budget(arm):
    docs = [
        SimpleNamespace(key=key, title="visible", body=f"text{i}")
        for i, key in enumerate(("PRIVATE-0", "PRIVATE-1"))
    ]
    bridge = SimpleNamespace(
        LocalIndex=lambda pool: SimpleNamespace(
            lookup={p.key: p for p in pool}, rank=lambda q, weight=0: pool
        ),
        budget_context=lambda q, rows, cap: (
            rows[1:],
            {"status": "ADMITTED", "evidence_bytes": 80},
        ),
    )
    message, ids = render(bridge, "query", docs, arm)
    assert "PRIVATE" not in message and ids == {"P01": "PRIVATE-1"}
    with pytest.raises(ValueError):
        render(bridge, "query", docs * 2, "bm25")


def test_fixed_draw():
    data = [{"question_decomposition": [None] * n} for n in (2, 3, 4) for _ in range(20)]
    assert len(set(sample(data))) == 48 and sample(data) == sample(data)
    with pytest.raises(ValueError):
        sample(data, 21)
