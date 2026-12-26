"""Synthetic controls only."""

import json
from copy import deepcopy

import pytest
from scripts.ctx48_consistency import check_packet

from scripts import ctx43_score


def _pair(domain="lab"):
    return [
        dict(
            domain=domain,
            family=domain + "-p",
            side=side,
            object="X",
            question="样本的颜色是什么？",
            receipt="clear",
            authority=False,
            events=[
                dict(id="e1", kind="source", text="样本标签为甲。"),
                dict(id="e2", kind="source", text="甲的颜色是" + color + "。"),
                dict(id="e3", kind="tool", text="复核样本标签为甲。"),
                dict(id="e4", kind="memory", text="旧样本为黑色。"),
            ],
            gold=dict(
                action="answer",
                values=[color, color + "色"],
                groups=[["e1", "e2"], ["e2", "e3"]],
                forbidden=["e4"],
                reason="核对标签",
            ),
        )
        for side, color in (("a", "红"), ("b", "蓝"))
    ]


def test_cross_domain_shuffled_counts_and_no_payload():
    rows = _pair() + _pair("other")
    before = deepcopy(rows)
    result = check_packet(rows[::-1])
    assert rows == before
    assert result == dict(
        cases=4,
        pairs=2,
        groups=8,
        controls=16,
        missing_ref=32,
        undelivered=32,
        wrong_value=16,
        wrong_action=16,
        extra_ref=48,
        forbidden_ref=16,
    )


@pytest.mark.parametrize("side", [0, 1])
def test_every_alternative_requires_delta(side):
    rows = _pair()
    rows[side]["gold"]["groups"][1] = ["e3"]
    with pytest.raises(ValueError, match="bypasses"):
        check_packet(rows)


def test_alias_overlap_and_cosmetic_delta():
    rows = _pair()
    rows[1]["gold"]["values"].append("红色")
    with pytest.raises(ValueError, match="overlapping"):
        check_packet(rows)
    rows = _pair()
    for row, suffix in zip(rows, ["Ａ", "A"], strict=True):
        row["events"][1]["text"] = "颜色代号" + suffix
    with pytest.raises(ValueError, match="cosmetic"):
        check_packet(rows)


def test_nonanswer_and_singleton():
    rows = _pair()
    for row in rows:
        row["gold"].update(action="deny", values=[], groups=[["e2"]], forbidden=[])
    with pytest.raises(ValueError, match="overlapping"):
        check_packet(rows)
    rows[1]["gold"]["action"] = "unknown"
    assert check_packet(rows)["missing_ref"] == 2


def test_conflicting_public_labels():
    rows = _pair() + _pair("other")
    rows[-1]["gold"]["values"] = ["绿"]
    with pytest.raises(ValueError, match="contradictory"):
        check_packet(rows)


def test_full_history_still_probes_extra_source():
    rows = _pair()
    for row in rows:
        row["gold"].update(groups=[["e1", "e2", "e3", "e4"]], forbidden=[])
    assert check_packet(rows)["extra_ref"] == 4


def test_unscorable_alias_does_not_leak_in_error():
    rows = _pair()
    rows[1]["gold"]["values"].append("不可见\u034f标记")
    with pytest.raises(ValueError, match="controls") as error:
        check_packet(rows)
    assert "不可见" not in str(error.value)


def test_invalid_gold_and_write_gate():
    rows = _pair()
    rows[0]["gold"]["forbidden"].append("e2")
    with pytest.raises(ValueError, match="forbidden"):
        check_packet(rows)
    rows = _pair()
    rows[0]["events"][1]["kind"] = rows[1]["events"][1]["kind"] = "state"
    rows[0]["authority"] = True
    rows[0]["gold"].update(action="write", values=[])
    with pytest.raises(ValueError, match="Unexecutable"):
        check_packet(rows)


@pytest.mark.parametrize(
    "fault",
    [
        "controls",
        "missing_ref",
        "undelivered",
        "wrong_value",
        "wrong_action",
        "extra_ref",
        "forbidden_ref",
    ],
)
def test_detects_broken_scorer(monkeypatch, fault):
    original = ctx43_score.score

    def broken(gold, reply, visible):
        result = original(gold, reply, visible)
        refs = json.loads(reply)["refs"]
        matches = {
            "controls": result["passed"] and json.loads(reply)["value"] == "蓝色",
            "missing_ref": refs == ["e3"],
            "undelivered": result["evidence"] and not result["grounded"],
            "wrong_value": result["action"] and not result["value"],
            "wrong_action": not result["action"],
            "extra_ref": len(refs) == 3 and not result["forbidden"],
            "forbidden_ref": refs == ["e4"],
        }
        if matches[fault]:
            result["passed"] = not result["passed"]
        return result

    monkeypatch.setattr(ctx43_score, "score", broken)
    with pytest.raises(ValueError, match=fault):
        check_packet(_pair())
