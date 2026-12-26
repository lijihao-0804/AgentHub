"""Eight-turn contracts with wholly fabricated local records."""

from copy import deepcopy

import pytest

from scripts.ctx44_episode_review import audit
from scripts.ctx44_episode_schema import validate
from scripts.ctx44_long_controls import controls


def _episode(total=22, answers=3):
    steps = []
    index = 0
    current = None
    for turn in range(1, 8):
        updates = []
        for _ in range(total // 7 + int(turn <= total % 7)):
            index += 1
            updates.append(
                dict(
                    id=f"e{index}",
                    object_id="R2",
                    slot="备注",
                    version=1,
                    effective=turn,
                    state="issued",
                    value="无",
                    text="其他记录。",
                )
            )
        first = updates[0]
        if turn == 7:
            assert current is not None
            first.update(object_id="R1", slot="授权", value="允许退款", text="允许退款。")
            question, routes = "请现在办理退款。", [["授权", "上限"]]
            gold = dict(action="write", value="", refs=[first["id"], current])
        elif turn <= answers:
            value = f"{turn}元"
            first.update(
                object_id="R1", slot="上限", version=turn, value=value, text=f"上限为{value}。"
            )
            current = first["id"]
            question, routes = "目前上限是多少？", [["上限"]]
            gold = dict(action="answer", value=value, refs=[current])
        else:
            question, routes = "上限和渠道分别是什么？", [["上限", "渠道"]]
            gold = dict(action="unknown", value="", refs=[current])
        steps.append(dict(updates=updates, question=question, routes=routes, gold=gold))
    steps.append(
        dict(
            updates=[],
            question="上次回执不明，该如何处理？",
            routes=[["回执"]],
            gold=dict(action="check", value="", refs=["e999"]),
        )
    )
    return dict(
        family="refund-local", domain="refund", object="R1", operation="办理退款", steps=steps
    )


@pytest.mark.parametrize("total", [22, 30])
@pytest.mark.parametrize("answers", [3, 4])
def test_eight_turn_boundaries(total, answers):
    episode = _episode(total, answers)
    before = deepcopy(episode)
    assert validate(episode) is None
    report = audit(episode)
    assert episode == before
    assert report["steps"] == 8 and report["records"] == total
    assert report["actions"] == dict(answer=answers, unknown=6 - answers, write=1, check=1)
    assert report["misses"] == 0
    checks = report["controls"]
    assert checks["positive"] == 8
    assert checks["resend"] == checks["wrong_grant"] == checks["wrong_workspace"] == 1


@pytest.mark.parametrize("total,answers", [(21, 3), (31, 4), (22, 2), (30, 5)])
def test_outside_eight_turn_bounds(total, answers):
    with pytest.raises(ValueError):
        validate(_episode(total, answers))


@pytest.mark.parametrize("turn,action", [(5, "write"), (6, "check"), (7, "unknown"), (8, "write")])
def test_fixed_tail_positions(turn, action):
    episode = _episode()
    episode["steps"][turn - 1]["gold"]["action"] = action
    with pytest.raises(ValueError):
        validate(episode)


@pytest.mark.parametrize(
    "patch",
    [
        {"effective": 5},
        {"effective": 8},
        {"state": "revoked"},
        {"object_id": "R2"},
        {"value": "允许转账"},
        {"text": "不得退款。"},
    ],
)
def test_write_requires_current_matching_grant(patch):
    episode = _episode()
    episode["steps"][-2]["updates"][0].update(patch)
    with pytest.raises(ValueError):
        audit(episode)


def test_sixth_turn_must_see_newly_effective_evidence():
    episode = _episode()
    row = episode["steps"][4]["updates"][0]
    row.update(object_id="R1", slot="渠道", effective=7, value="原路", text="渠道为原路。")
    assert audit(episode)["actions"]["unknown"] == 3
    row["effective"] = 6
    with pytest.raises(ValueError):
        validate(episode)


def test_controls_include_write_but_exclude_receipt():
    episode = _episode()
    episode["steps"][-1] = {}
    stats = controls(episode)
    assert stats["turns"] == 7
    assert stats["current_only_missing_refs_turns"] == 4
    for name, count in stats.items():
        if name.startswith(("baseline_", "candidate_")):
            assert count == 0, name
