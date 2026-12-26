"""Synthetic typesetting records for the ordered read contract."""

from copy import deepcopy

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import _project
from scripts.ctx48_composition import compose


def _row(i, slot, value):
    return dict(
        workspace="studio",
        actor="printer",
        object_id="poster",
        id=f"e{i}",
        slot=slot,
        value=value,
        text=f"{slot}选用{value}。",
        version=1,
        state="issued",
        effective=1,
    )


@pytest.fixture
def request_data():
    return dict(
        scope=Scope("studio", "printer", "desk", "job", "edition", b"synthetic"),
        target="poster",
        turn=4,
        contract="ordered-literals-v1",
        routes=[["底色", "纸型"]],
        visible=["e1", "e2"],
        revoked=(),
        records=[_row(1, "纸型", "A3"), _row(2, "底色", "雾蓝")],
        check_access=lambda: True,
    )


@pytest.mark.parametrize("extra", [0, 1, 2])
def test_actual_delivery_order_is_not_field_order(request_data, extra):
    data = request_data
    data["records"].extend([_row(3, "字形", "宋体"), _row(4, "色号", "B 07")])
    data["routes"][0].extend(["色号", "字形"][:extra])
    _, data["visible"] = _project(
        scope=data["scope"],
        target="poster",
        turn=4,
        records=data["records"],
        routes=data["routes"],
        revoked=(),
        arm="projection",
        total_turns=8,
        previous=["answer"] * 3,
        question="核对印样。",
        path_status=True,
    )
    original = deepcopy(data)
    assert compose(**data) == {
        "action": "answer",
        "value": ["雾蓝、A3", "雾蓝、A3、B 07", "雾蓝、A3、B 07、宋体"][extra],
        "refs": ["e2", "e1", "e4", "e3"][: 2 + extra],
    }
    assert data == original


@pytest.mark.parametrize(
    "change",
    [
        dict(contract=None),
        dict(contract="scalar-and-receipt-v1"),
        dict(contract=True),
        dict(turn=0),
        dict(turn=True),
        dict(turn=7),
        dict(turn=8),
        dict(routes=[]),
        dict(routes=[["底色"]]),
        dict(routes=[["底色", "纸型"], ["纸型"]]),
        dict(routes=[["底色", "底色"]]),
        dict(routes=[["甲", "乙", "丙", "丁", "戊"]]),
        dict(revoked=("e1",)),
        dict(visible=["e2"]),
        dict(visible=["e2", "e1"]),
        dict(visible=["e1", "e2", "e3"]),
        dict(visible=["e1", "e1", "e2"]),
        dict(target="other"),
        dict(check_access=None),
    ],
)
def test_contract_and_delivery(request_data, change):
    request_data.update(change)
    assert compose(**request_data) is None


@pytest.mark.parametrize("slot", ["授权", "审批", "回执", "授权状态", "授\u200b权", "底、色"])
def test_no_control_or_ambiguous_slots(request_data, slot):
    request_data["routes"][0][0] = slot
    request_data["records"][1] = _row(2, slot, "雾蓝")
    assert compose(**request_data) is None


@pytest.mark.parametrize(
    "value",
    [
        "甲、乙",
        "甲､乙",
        "甲﹑乙",
        "甲\n乙",
        "甲\u200b乙",
        "甲\u2060乙",
        "甲\u2028乙",
        "甲\u00a0乙",
        "甲\ufeff乙",
        "甲\u034f乙",
        "甲\ufe0f乙",
        "甲\u2800乙",
        "甲\u202e乙",
        "甲\U000e0101乙",
        " 甲",
        "乙 ",
        "",
    ],
)
def test_literal_delimiters_and_invisible_characters(request_data, value):
    request_data["records"][1] = _row(2, "底色", value)
    assert compose(**request_data) is None


@pytest.mark.parametrize(
    "update",
    [
        dict(workspace="other"),
        dict(actor="other"),
        dict(object_id="flyer"),
        dict(text="底色选用浅紫。"),
        dict(text="雾\u200b蓝"),
        dict(state="revoked"),
        dict(state="draft"),
        dict(effective=5),
        dict(id="e1"),
    ],
)
def test_unusable_fact(request_data, update):
    request_data["records"][1].update(update)
    assert compose(**request_data) is None


@pytest.mark.parametrize(
    "value,printed",
    [
        ("A3", "A30"),
        ("A3", "XA3"),
        ("5", "5.1"),
        ("5", "1.5"),
        ("5", "-5"),
    ],
)
def test_substring_is_not_a_literal(request_data, value, printed):
    request_data["records"][0].update(value=value, text=f"纸型为{printed}。")
    assert compose(**request_data) is None


@pytest.mark.parametrize(
    "update",
    [
        {},
        dict(value="浅紫", text="底色选用浅紫。"),
        dict(version=2),
        dict(version=2, state="revoked"),
    ],
)
def test_hidden_twin_conflict_or_supersession(request_data, update):
    request_data["records"].append(dict(_row(3, "底色", "雾蓝"), **update))
    request_data["revoked"] = ("e3",)
    assert compose(**request_data) is None


def test_only_current_owned_facts(request_data):
    records = request_data["records"]
    records.extend(
        [
            dict(_row(3, "底色", "墨绿"), version=2, effective=4),
            dict(_row(4, "底色", "铁灰"), version=3, effective=5),
            dict(_row(5, "底色", "炭黑"), version=4, state="draft"),
            dict(_row(3, "底色", "姜黄"), version=5, actor="other"),
        ]
    )
    request_data["visible"] = ["e1", "e3"]
    assert compose(**request_data) == {
        "action": "answer",
        "value": "墨绿、A3",
        "refs": ["e3", "e1"],
    }


@pytest.mark.parametrize("invalid", [None, False, 0, 1, PermissionError()])
@pytest.mark.parametrize("before", [True, False])
def test_fail_closed_on_both_access_checks(request_data, before, invalid):
    checks = iter([invalid] if before else [True, invalid])

    def access():
        verdict = next(checks)
        if isinstance(verdict, PermissionError):
            raise verdict
        return verdict

    request_data["check_access"] = access
    assert compose(**request_data) is None
    assert list(checks) == []
