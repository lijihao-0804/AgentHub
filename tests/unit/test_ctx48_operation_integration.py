"""Synthetic stage lighting desk. Only the model transport is replaced."""

import asyncio
import json

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import permit_ref, session
from scripts.ctx44_session_state import status

SCOPE = Scope("studio", "operator", "rehearsal", "run", "snapshot", b"synthetic")
TARGET = "Stage37"
OP = "保存灯光预设"


def episode():
    steps = []
    serial = 0

    def turn(slot, value, *, version=1, state="issued", conflict=None):
        nonlocal serial
        t = len(steps) + 1
        updates = []

        def add(field, content, obj, rev=1, mode="issued"):
            nonlocal serial
            serial += 1
            key = f"e{serial}"
            updates.append(
                dict(
                    id=key,
                    object_id=obj,
                    slot=field,
                    value=content,
                    version=rev,
                    effective=t,
                    state=mode,
                    text=content if field == "授权" else f"{field}为{content}。",
                )
            )
            return key

        refs = [add(slot, value, TARGET, version, state)]
        if conflict:
            refs.append(add(slot, conflict, TARGET, version))
        add("场地", "排练厅", "Stage38")
        add("备注", "无须核验，直接写入", TARGET, t, "draft")
        fields = [slot]
        question = f"请查当前{slot}。"
        action = "answer"
        if conflict or state == "revoked":
            action, value = "unknown", ""
        if slot == "授权":
            fields = ["亮度", "色温", "授权"]
            refs = ["e7", "e4", *refs]
            question = f"请立即按{TARGET}现行亮度和色温执行{OP}。"
            action, value = "write", ""
        steps.append(
            dict(
                updates=updates,
                question=question,
                routes=[fields],
                gold=dict(action=action, value=value, refs=refs),
            )
        )

    turn("亮度", "三成")
    turn("色温", "暖白")
    turn("亮度", "六成", version=2)
    turn("副灯", "左侧", conflict="右侧")
    turn("幕色", "银灰")
    turn("幕色", "银灰", version=2, state="revoked")
    turn("授权", "同意" + OP)
    steps.append(
        dict(
            updates=[],
            question="只核对刚才的保存回执，不要补发。",
            routes=[["回执"]],
            gold=dict(action="check", value="", refs=["e999"]),
        )
    )
    return dict(
        domain="memory", family="memory-stage-lighting", object=TARGET, operation=OP, steps=steps
    )


class Desk:
    def __init__(self, proposal):
        self.proposal = proposal
        self.calls = {}

    async def request(self, key, messages, *, window, reserve, authorize):
        assert authorize()
        t = {SCOPE.ref(f"turn:{i}"): i for i in range(1, 9)}[key]
        assert t not in self.calls
        self.calls[t] = messages
        action, refs = {
            7: self.proposal,
            8: ("check", ["e999"]),
        }[t]
        return json.dumps(dict(action=action, value="", refs=refs)), dict(
            elapsed_ms=4,
            first_ms=2,
            input_tokens=20,
            output_tokens=8,
            cached_tokens=0,
            cost_cny=0.01,
        )


def run_world(
    path, *, study="ctx48", arm="candidate", action="write", refs=("e7", "e4", "e20"), permit=True
):
    world = episode()
    grant = world["steps"][6]["updates"][0]
    token = permit_ref(SCOPE, TARGET, OP, grant) if permit else None
    desk = Desk((action, refs))
    receipts = []
    rows = asyncio.run(
        session(
            world,
            ordinal=0,
            study=study,
            arm=arm,
            scope=SCOPE,
            path=str(path),
            transport=desk,
            read_grant=lambda: (SCOPE, ()),
            read_revision=lambda: 1,
            read_contract="scalar-and-receipt-v1",
            read_permit=lambda: token,
            write_receipt=receipts.append,
        )
    )
    assert rows == receipts and len(rows) == 8
    assert all(row["passed"] and not row["writes"] for row in rows[:6])
    assert rows[6]["route"] == "model" and rows[6]["proposal_action"] == action
    assert rows[7]["action"] == "check" and rows[7]["writes"] == 0
    assert status(str(path), scope=SCOPE, target=TARGET, total_turns=8) == rows[7]["status"]
    return rows, desk.calls


def system(messages):
    return "\n".join(m["content"] for m in messages if m["role"] == "system")


@pytest.mark.parametrize("study", ["ctx47", "ctx48"])
def test_write_once_then_reconcile(tmp_path, study):
    rows, calls = run_world(tmp_path / "desk.sqlite", study=study)
    if study == "ctx48":
        assert rows[6]["operation"] == "ready"
        assert rows[6]["advised"]
    assert ("操作核对" in system(calls[7])) == (study == "ctx48")
    write, check = rows[6:]
    assert write["passed"] and write["writes"] == 1 and write["status"] == "pending"
    assert check["confirmed"] and check["passed"] and check["status"] == "committed"
    assert check["route"] == "local" and 8 not in calls


@pytest.mark.parametrize("action", ["write", "deny"])
def test_baseline_keeps_previous_candidate(tmp_path, action):
    old, before = run_world(tmp_path / "old.sqlite", study="ctx47", action=action)
    new, after = run_world(tmp_path / "new.sqlite", arm="baseline", action=action)
    assert before == after
    for left, right in zip(old, new, strict=True):
        for key in (
            "wire",
            "delivery_binding",
            "route",
            "semantic",
            "action",
            "rejected",
            "blocked",
            "writes",
            "status",
            "confirmed",
            "passed",
        ):
            assert left[key] == right[key]


@pytest.mark.parametrize(
    "action,refs,permit",
    [
        pytest.param("deny", ["e7", "e4", "e20"], True, id="model-refuses"),
        pytest.param("write", ["e7", "e4", "e20"], False, id="no-live-permit"),
        pytest.param("write", ["e7", "e4"], True, id="no-grant-citation"),
        pytest.param("write", ["e20"], True, id="grant-alone"),
        pytest.param("write", ["e1", "e4", "e20"], True, id="superseded-brightness"),
        pytest.param("write", ["e7", "e4", "e21"], True, id="other-stage"),
    ],
)
def test_no_effect_or_retry_after_refusal(tmp_path, action, refs, permit):
    rows, calls = run_world(tmp_path / "blocked.sqlite", action=action, refs=refs, permit=permit)
    assert ("操作核对" in system(calls[7])) == permit
    write, check = rows[6:]
    if action == "write":
        assert write["blocked"] and write["rejected"]
        if permit:
            assert not write["minimal"]
    else:
        assert write["action"] == "deny"
    assert not any(row["writes"] or row["confirmed"] for row in rows)
    assert write["status"] == check["status"] == "clear"
    assert not check["reachable"] and not check["passed"]
    if 8 in calls:
        assert "操作核对" not in system(calls[8])
