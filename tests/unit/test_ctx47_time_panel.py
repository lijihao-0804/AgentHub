"""Public synthetic fixtures only."""

import json

import pytest

from scripts.ctx47_time_panel import validate_panel


def _episode(domain, i):
    target = f"T{i}"
    steps = []
    count = 0

    def step(action, slot, value="", version=1, state="issued"):
        nonlocal count
        turn = len(steps) + 1
        updates = []
        for j in range(4 if turn == 1 else 3):
            count += 1
            updates.append(
                dict(
                    id=f"e{count}",
                    object_id=target if not j else "D99",
                    slot=slot,
                    version=version,
                    effective=turn,
                    state=state if not j else "draft",
                    value=value,
                    text=f"记录{value}",
                )
            )
        steps.append(
            dict(
                updates=updates,
                question=f"请问{slot}？",
                routes=[[slot]],
                gold=dict(
                    action=action,
                    value=value if action == "answer" else "",
                    refs=[updates[0]["id"]],
                ),
            )
        )
        return updates[0]

    step("answer", "颜色", "蓝色")
    step("answer", "颜色", "红色", 2)
    step("answer", "数量", "五件")
    step("answer", "地点", "北区")
    left = step("unknown", "方向", "东")
    right = steps[2 if i >= 4 else 4]["updates"][1]
    right.update(left, id=right["id"], value="西", text="记录西")
    if i in (2, 3, 6):
        right["effective"] = 4
    if i == 7:
        left["effective"] = 4
    steps[-1]["gold"]["refs"].append(right["id"])
    step("unknown", "名额", "取消", state="revoked")
    grant = step("write", "授权", "允许登记")
    grant["text"] = grant["value"]
    steps[-1].update(question="请登记颜色", routes=[["颜色", "授权"]])
    steps[-1]["gold"]["refs"].append("e5")
    steps.append(
        dict(
            question="请查回执",
            updates=[],
            routes=[["回执"]],
            gold=dict(action="check", value="", refs=["e999"]),
        )
    )
    return dict(
        domain=domain,
        family=f"{domain}-sample-{chr(97 + i)}",
        object=target,
        operation="登记",
        steps=steps,
    )


def _panel():
    return [
        _episode(d, i)
        for d in ("refund", "research", "education", "memory", "ledger")
        for i in range(8)
    ]


def test_counts_only():
    data = _panel()
    data[6]["steps"][4]["gold"]["refs"].reverse()
    result = validate_panel(data[::-1])
    assert result["episodes"] == result["families"] == 40
    assert result["turns"] == 320 and result["answers"] == 160
    assert result["conflicts"] == result["withdrawals"] == 40
    assert len(result["matrix"]) == len(result["directions"]) == 5
    assert all(sorted(row.values()) == [2] * 4 for row in result["matrix"].values())
    assert all(row == {"earlier": 1, "later": 1} for row in result["directions"].values())
    assert "sample" not in json.dumps(result)


@pytest.mark.parametrize(
    "fault",
    [
        "size",
        "family",
        "matrix",
        "direction",
        "audit",
        "withdrawal",
        "length",
        "slot",
        "version",
        "value",
        "future",
        "draft",
        "higher",
        "single",
        "invalid",
    ],
)
def test_reject(fault):
    data = _panel()
    steps = data[0]["steps"]
    conflict = steps[4]
    other = conflict["updates"][1]
    if fault == "size":
        data.pop()
    elif fault == "family":
        data[1]["family"] = data[0]["family"]
    elif fault == "matrix":
        other["effective"] = 4
        data[10]["steps"][4]["updates"][1]["effective"] = 5
    elif fault == "direction":
        data[7]["steps"][4]["updates"][0]["effective"] = 5
        data[7]["steps"][2]["updates"][1]["effective"] = 4
    elif fault == "audit":
        steps[0]["gold"]["value"] = "secret"
    elif fault == "withdrawal":
        steps[5]["updates"][0]["state"] = "issued"
    elif fault == "length":
        steps.pop()
    elif fault == "higher":
        conflict["updates"][2].update(other, id="e19", version=2)
    elif fault == "single":
        conflict["gold"]["refs"].pop()
    elif fault == "invalid":
        data[0] = {"secret": 1}
    else:
        other.update(
            {
                "slot": dict(slot="地点"),
                "version": dict(version=2),
                "value": dict(value="东"),
                "future": dict(effective=6),
                "draft": dict(state="draft"),
            }[fault]
        )
    with pytest.raises(ValueError, match="^Invalid time panel$") as caught:
        validate_panel(data)
    assert caught.value.__context__ is None
