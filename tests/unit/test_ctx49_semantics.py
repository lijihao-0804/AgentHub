"""No live accounts. Exercise local reads and the independent provider gate."""

from copy import deepcopy

import pytest

from scripts import ctx49_semantics as proof
from tests.unit import test_ctx48_composition as simple
from tests.unit import test_ctx48_composition_session as shared

request_data = simple.request_data


@pytest.mark.parametrize(
    "text",
    [
        "当前纸型已确认为「A3」。",
        "poster的现行纸型为A3。",
        "核定的纸型选用A3",
        "经复核，poster：纸型定为“A3”。",
        "纸型登记为A3，已生效。",
    ],
)
def test_exact_span(text, request_data):
    data = dict(request_data, contract=proof.CONTRACT)
    row = data["records"][0]
    row["text"] = text
    marker = proof.witness(row)
    assert marker.field_bound and text[marker.start : marker.end] == "A3"
    original = deepcopy(data)
    parsed = proof.compose(**data)
    assert parsed == dict(action="answer", refs=["e2", "e1"], value="雾蓝、A3")
    assert proof.verify(parsed, **data) == (parsed, "verified")
    assert data == original


@pytest.mark.parametrize(
    "text",
    [
        "纸型并非A3",
        "废稿纸型选用A3",
        "poster2纸型为A3",
        "纸型为A3-2",
        "纸型为A3，待核准",
        "纸型为A3，已作废。",
        "纸型为 A3 或 A4",
        "纸型为A3。改为A4。",
        "纸型为 A3.5",
        "纸型为Ａ3",
        "纸型为A3\u200d。",
        "纸型不是A3",
        "纸型原为A3",
        "发票纸型为A3。",
        "纸型为“ A3 ”",
        "新纸型为A3，原纸型已失效",
        "如核准，纸型为A3。",
    ],
)
def test_mentions_cannot_be_laundered_through_a_model(text, request_data):
    data = dict(request_data, contract=proof.CONTRACT)
    data["records"][0]["text"] = text
    assert proof.compose(**data) is None
    parsed = dict(action="answer", refs=["e2", "e1"], value="雾蓝、A3")
    assert proof.verify(parsed, **data) == (parsed, "contradiction")


def test_one_field_and_late_revoke(request_data):
    data = dict(request_data, contract=proof.CONTRACT, routes=[["纸型"]], visible=["e1"])
    data["records"][0]["text"] = "纸型为A3，已撤回。"
    proposal = dict(action="answer", refs=["e1"], value="A3")
    assert proof.verify(proposal, **data)[1] == "contradiction"
    data["records"][0]["text"] = "纸型为A3。"
    ticks = iter([True, False])
    data["check_access"] = lambda: next(ticks, False)
    with pytest.raises(PermissionError):
        proof.verify(proposal, **data)


@pytest.mark.parametrize(
    "fault", ["actor", "workspace", "hidden", "revoked", "grant", "contract", "version"]
)
def test_scope_precedes_text(fault, request_data):
    data = dict(request_data, contract=proof.CONTRACT)
    row = data["records"][0]
    if fault in ("actor", "workspace"):
        row[fault] = "other"
    elif fault == "hidden":
        data["visible"] = ["e2"]
    elif fault == "revoked":
        data["revoked"] = ("e1",)
    elif fault == "grant":
        data["check_access"] = lambda: False
    elif fault == "contract":
        data["contract"] = "ordered-literals-v1"
    else:
        data["records"].append(dict(row, id="e3", version=2, effective=2))
    assert proof.compose(**data) is None


@pytest.mark.asyncio
async def test_same_eight_turn_world_with_and_without_proof(tmp_path, monkeypatch):
    original = shared._world

    def richer(**options):
        episode = original(**options)
        episode["steps"][2]["updates"][0]["text"] = "经复核，当前数量确认为五件。"
        return episode

    monkeypatch.setattr(shared, "_world", richer)
    old, baseline = await shared._run(tmp_path, "ctx49", "baseline", contract=shared.CONTRACT)
    new, candidate = await shared._run(tmp_path, "ctx49", "candidate", contract=shared.CONTRACT)
    assert 3 in baseline and not old[2]["passed"]
    assert 3 not in candidate and new[2]["passed"]
    assert new[2]["route"] == "local"
