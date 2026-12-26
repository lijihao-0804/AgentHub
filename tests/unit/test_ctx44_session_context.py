from copy import deepcopy

import pytest

from scripts.ctx44_session_context import prepare


def _row(n, slot="上限", **changes):
    return {
        "workspace": "local",
        "actor": "owner",
        "object_id": "A1",
        "id": f"e{n}",
        "slot": slot,
        "version": 1,
        "effective": 1,
        "state": "issued",
        "value": "仅供裁决",
        "text": f"原始记录第{n}条。",
        **changes,
    }


def _view(records, **kwargs):
    options = {
        "workspace": "local",
        "actor": "owner",
        "object_id": "A1",
        "turn": 3,
        "routes": [["上限"]],
        "candidate": True,
    }
    return prepare(records, **(options | kwargs))


def _ids(records, **kwargs):
    return [row["id"] for row in _view(records, **kwargs)]


@pytest.mark.parametrize("candidate", [False, True])
def test_foreign_scopes_with_reused_ids(candidate):
    own = _row(1)
    records = [
        _row(1, actor="elsewhere", text="不应出现", version=3),
        own,
        _row(1, workspace="elsewhere", state="revoked", text="不应出现", version=4),
        _row(2, object_id="B1"),
        _row(3, "授权", object_id="B1"),
        _row(4, "回执", object_id="B1"),
    ]
    before = deepcopy(records)
    result = _view(records, candidate=candidate)
    assert result == _view([own] if candidate else [own, records[3]], candidate=candidate)
    assert _ids(records, candidate=candidate) == (["e1"] if candidate else ["e1", "e2"])
    assert records == before
    assert "不应出现" not in str(result)
    assert "仅供裁决" not in str(result)
    assert set(result[0]) == {"id", "kind", "text"}
    assert result[0]["kind"] == "source"
    for part in ("A1", "上限", "版本=1", "生效轮=1", "issued", own["text"]):
        assert part in result[0]["text"]


def test_alternative_routes_no_noise_and_original_order():
    rows = [
        _row(1),
        _row(2, "交付"),
        _row(3, "复核"),
        _row(4, "附件"),
        _row(5, version=2, effective=3),
        _row(6, version=3, effective=99),
        _row(7, version=4, state="draft"),
        _row(8, version=2, effective=3),
    ]
    routes = [["上限", "复核"], ["交付"]]
    assert _ids(rows, routes=routes, turn=2) == ["e1", "e2", "e3"]
    assert _ids(rows, routes=routes) == ["e2", "e3", "e5"]
    assert _ids(rows, candidate=False) == [r["id"] for r in rows]
    assert _ids(rows, revoked_ids=("e5",)) == ["e8"]


def test_conflict_requires_two_distinct_visible_witnesses():
    rows = [
        _row(1),
        _row(2, version=2),
        _row(3, version=2),
        _row(4, version=2, value="不同"),
        _row(5, version=2, value="其他"),
    ]
    assert _ids(rows) == ["e2", "e4"]
    assert _ids(rows, revoked_ids=("e2", "e4")) == ["e3", "e5"]
    assert _ids(rows, revoked_ids=("e4", "e5")) == []
    rows.append(_row(6, version=2, state="revoked"))
    assert _ids(rows) == ["e6"]
    assert _ids(rows, revoked_ids=("e6",)) == []


@pytest.mark.parametrize("state", ["revoked", "issued"])
def test_access_revocation_blocks_body_and_candidate_fallback(state):
    rows = [_row(1), _row(2, version=2, state=state, text="受限正文")]
    for candidate in (True, False):
        result = _view(rows, candidate=candidate, revoked_ids=("e2",))
        assert "受限正文" not in str(result)
        assert [r["id"] for r in result] == ([] if candidate else ["e1"])


def test_six_turn_accumulated_context_and_receipt():
    rows = [_row(1)]
    assert _ids(rows, turn=1) == ["e1"]
    rows.append(_row(2, version=2, effective=2, value="变更"))
    assert _ids(rows, turn=2) == ["e2"]
    rows.append(_row(3, "授权状态", text="尚未取得授权。"))
    assert _ids(rows, routes=[["上限", "授权"]]) == ["e2", "e3"]
    rows.append(_row(4, "授权", state="draft"))
    assert _ids(rows, turn=4, routes=[["授权"]]) == ["e3"]
    rows.append(_row(5, "授权", effective=5, version=2))
    projected = _view(rows, turn=5, routes=[["授权", "上限"]])
    assert [(r["id"], r["kind"]) for r in projected] == [("e2", "source"), ("e5", "user")]
    rows.append(_row(999, "回执", effective=6, text="已提交未确认。"))
    result = _view(rows, turn=6, routes=[["回执"]])
    assert [(r["id"], r["kind"]) for r in result] == [("e999", "state")]
    assert _view([], turn=6, routes=[["回执"]]) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"turn": True},
        {"turn": 7},
        {"actor": ""},
        {"candidate": 1},
        {"routes": [[]]},
        {"revoked_ids": "e1"},
        {"revoked_ids": (None,)},
    ],
)
def test_invalid_request(kwargs):
    with pytest.raises(ValueError):
        _view([_row(1)], **kwargs)


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"effective": 0},
        {"effective": 100},
        {"state": "bad"},
        {"text": "文" * 65},
        {"text": ""},
        {"extra": "unexpected"},
    ],
)
def test_invalid_record(changes):
    with pytest.raises(ValueError):
        _view([_row(1, **changes)])
