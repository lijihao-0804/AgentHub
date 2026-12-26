"""Only public, synthetic DEV episodes. Never construct a receipt or invoke a model."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from scripts import ctx44_long_controls as module

_PATH = Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_sessions_v1.json"
_DEV = json.loads(_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("episode", _DEV, ids=lambda e: e["family"])
def test_public_dev_isolation_and_carry_over(episode):
    original = deepcopy(episode)
    stats = module.controls(episode)
    assert stats == module.controls(episode)
    assert episode == original
    assert stats["turns"] == 5
    assert stats["current_only_missed_groups"] >= stats["current_only_missed_turns"] >= 1
    assert stats["current_only_missing_refs_turns"] >= 1
    assert stats["stale_slots"] >= 1
    if episode["family"] in {"research-pollen", "education-recital"}:
        assert stats["complete_groups"] == 4
        assert stats["current_only_missed_groups"] == stats["current_only_missed_turns"] == 1
        assert stats["current_only_missing_refs_turns"] == 1
        assert stats["current_only_false_ready"] == 0
        assert stats["collapsed_false_ready"] == int(episode["family"] == "research-pollen")
        assert stats["stale_after_withdrawal"] == int(episode["family"] == "education-recital")
    for name, value in stats.items():
        assert type(value) is int and value >= 0
        if name.startswith(("baseline_", "candidate_")):
            assert value == 0, name
    report = json.dumps(stats, ensure_ascii=False)
    assert episode["object"] not in report
    assert "标记" not in report
    assert all(step["question"] not in report for step in episode["steps"])


def _fixture():
    # Same version disagrees across turns. Later a withdrawal supersedes a repair.
    data = deepcopy(_DEV[0])
    target = data["object"]
    data["operation"] = "提交样本申请"
    for turn, step in enumerate(data["steps"][:5], 1):
        step["question"] = (
            f"请根据备用额度提交{target}的样本申请。" if turn == 5 else f"{target}的限额是多少？"
        )
        step["updates"] = []
        for index in range(4):
            key = f"e{4 * (turn - 1) + index + 1}"
            slot = ("限额", "备用", "备注", "单位")[index]
            if turn == 5 and index == 0:
                slot = "授权"
            if turn == 5 and index == 1:
                slot = "备注二"
            step["updates"].append(
                dict(
                    id=key,
                    object_id=target,
                    slot=slot,
                    version=(1 if turn == 5 else max(1, turn - 1)),
                    effective=turn,
                    state="revoked" if turn == 4 and index == 0 else "issued",
                    value=f"第{turn}项",
                    text=f"{target}的{slot}记录为第{turn}项。",
                )
            )
        step["routes"] = [["限额"]]
    data["steps"][4]["routes"] = [["授权", "备用"]]
    for step, (action, refs) in zip(
        data["steps"][:5],
        [
            ("answer", ["e1"]),
            ("unknown", ["e1", "e5"]),
            ("answer", ["e9"]),
            ("unknown", ["e13"]),
            ("write", ["e14", "e17"]),
        ],
        strict=True,
    ):
        step["gold"] = dict(
            action=action,
            value=step["updates"][0]["value"] if action == "answer" else "",
            refs=refs,
        )
    return data


def test_conflict_and_withdrawal_are_not_ordinary_context_loss():
    stats = module.controls(_fixture())
    assert stats["complete_groups"] == 3
    assert stats["current_only_missed_groups"] == stats["current_only_missed_turns"] == 1
    assert stats["current_only_missing_refs_turns"] == 2
    assert stats["current_only_false_ready"] == 1
    assert stats["conflict_slots"] == stats["collapsed_conflict_slots"] == 1
    assert stats["collapsed_false_ready"] == 1
    assert stats["stale_after_withdrawal"] == 1


def test_alternative_route_prevents_turn_loss_and_receipt_is_out_of_scope():
    data = _fixture()
    data["steps"][2]["routes"] += [["备注"]]
    data["steps"][2]["updates"][2]["slot"] = "新备注"
    data["steps"][2]["updates"][2]["version"] = 1
    data["steps"][1]["updates"][2]["version"] = 2
    data["steps"][5] = {}
    stats = module.controls(data)
    assert stats["current_only_missed_groups"] == 2
    assert stats["current_only_missed_turns"] == 1


@pytest.mark.parametrize("candidate", [False, True])
def test_foreign_text_and_reopened_text_detected_even_with_changed_id(monkeypatch, candidate):
    prepare = module.prepare
    denied_calls = 0

    def leaking(records, **kwargs):
        nonlocal denied_calls
        items = prepare(records, **kwargs)
        if kwargs["candidate"] != candidate:
            return items
        assert kwargs["turn"] <= 5
        if not kwargs.get("revoked_ids"):
            foreign = [r for r in records if r["actor"] != kwargs["actor"]]
            if foreign:
                items.append(dict(id="e400", kind="source", text=foreign[0]["text"]))
        elif len(kwargs["revoked_ids"]) == 4 * kwargs["turn"]:
            denied_calls += 1
            if denied_calls % 2 == 0:
                source = next(r for r in records if r["id"] in kwargs["revoked_ids"])
                items.append(dict(id="e401", kind="source", text=source["text"]))
        return items

    monkeypatch.setattr(module, "prepare", leaking)
    stats = module.controls(_fixture())
    arm, other = ("candidate", "baseline") if candidate else ("baseline", "candidate")
    assert stats[f"{arm}_foreign_leaks"] == stats[f"{arm}_projection_changes"] == 5
    assert stats[f"{arm}_reopen_leaks"] == stats[f"{arm}_reopen_changes"] == 5
    assert stats[f"{arm}_revoked_leaks"] == 0
    assert stats[f"{other}_foreign_leaks"] == stats[f"{other}_reopen_leaks"] == 0
