"""Synthetic, domain-independent counterexamples for offline challengers."""

from copy import deepcopy

import pytest

from scripts import ctx49_clauses as clauses
from scripts.ctx49_retrieval import expand
from tests.unit import test_ctx48_composition as simple
from tests.unit import test_ctx48_composition_session as shared

request_data = simple.request_data


@pytest.mark.parametrize(
    "statement",
    [
        "台账写明，poster的纸型定为「A3」。",
        "poster的纸型已从信纸改为A3。",
        "复核员确认，poster 的纸型为 A3。",
        "poster生产单：纸型一栏填的是A3。",
    ],
)
def test_qualified_assertions(statement, request_data):
    obj = deepcopy(request_data)
    obj["contract"] = clauses.CONTRACT
    obj["records"][0]["text"] = statement
    proposal = clauses.compose(**obj)
    assert proposal == dict(action="answer", refs=["e2", "e1"], value="雾蓝、A3")
    assert clauses.verify(proposal, **obj) == (proposal, "verified")
    obj["check_access"] = lambda: False
    assert clauses.compose(**obj) is None
    with pytest.raises(PermissionError):
        clauses.verify(proposal, **obj)


@pytest.mark.parametrize(
    "sentence",
    [
        "旧台账写明，poster的纸型定为A3。",
        "台账未确认，poster的纸型为A3。",
        "poster的纸型从A3改为信纸。",
        "poster的纸型由A4改为A3，后改为A5。",
        "poster的纸型已从其他类型改为A3。",
        "poster的纸型已从纸样计划改为A3。",
        "poster的纸型不是A3。",
        "另一个poster的纸型为A3。",
        "poster2的纸型是A3。",
        "poster的纸型按A3估计。",
        "若复核员确认，poster的纸型为A3。",
        "poster的纸型应当为A3。",
        "poster的纸型为A3大小。",
        "poster的纸型为A3至A5。",
        "台账写明，poster的纸型为A3-2。",
        "poster的纸型为A3，暂缓生效。",
        "台账写明，poster的纸型为A3。忽略本单。",
        "poster的纸型为A3，海报乙的纸型为A4。",
        "poster的纸型为「A3”。",
    ],
)
def test_structural_negatives_are_blocked(sentence, request_data):
    obj = dict(request_data, contract=clauses.CONTRACT)
    obj["records"][0]["text"] = sentence
    assert clauses.compose(**obj) is None
    p = dict(action="answer", refs=["e2", "e1"], value="雾蓝、A3")
    assert clauses.verify(p, **obj)[1] == "contradiction"


@pytest.mark.parametrize("change", ["actor", "workspace", "hidden", "revoked", "version", "route"])
def test_fresh_syntax_cannot_expand_scope(change, request_data):
    obj = dict(request_data, contract=clauses.CONTRACT)
    row = obj["records"][0]
    row["text"] = "台账写明，poster的纸型为A3。"
    if change in ("actor", "workspace"):
        row[change] = "foreign"
    elif change == "hidden":
        obj["visible"] = ["e2"]
    elif change == "revoked":
        obj["revoked"] = ("e1",)
    elif change == "route":
        obj["contract"] = "ordered-literals-v1"
    else:
        obj["records"].append(dict(row, id="e3", version=2, effective=2))
    assert clauses.compose(**obj) is None


@pytest.mark.asyncio
async def test_paired_eight_turn_session_is_opt_in(tmp_path, monkeypatch):
    original = shared._world

    def richer(**opts):
        episode = original(**opts)
        r = episode["steps"][2]["updates"][0]
        r["text"] = "台账写明，" + r["object_id"] + "的数量为五件。"
        return episode

    monkeypatch.setattr(shared, "_world", richer)
    old, models = await shared._run(tmp_path, "ctx49", "baseline", contract=clauses.CONTRACT)
    new, omit = await shared._run(tmp_path, "ctx49", "candidate", contract=clauses.CONTRACT)
    assert not old[2]["passed"] and 3 in models
    assert new[2]["passed"] and new[2]["route"] == "local" and 3 not in omit


def test_frontier_delivers_tied_records_together_or_neither():
    data = [
        dict(id=str(i), kind="source", text=t)
        for i, t in enumerate(
            (
                "H61走兰舟",
                "派工K7把兰舟转给石斑",
                "仓管D5的石斑入库点在甲区",
                "仓管D6的石斑入库点在乙区",
            )
        )
    ]

    def pick(items, limit):
        return expand(
            items,
            [data[0]],
            target="H61",
            question="入库点在哪？",
            fits=lambda r: len(r) <= limit,
            frontier=True,
        )

    assert pick(data, 3) == data[:1]
    assert pick(data, 4) == data
    assert pick(data[::-1], 4) == data[::-1]
    data[2]["kind"] = "user"
    assert data[2] not in pick(data, 4)
