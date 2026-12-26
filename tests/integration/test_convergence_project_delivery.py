"""Synthetic DEV twins through signed Coach turns, model input and public replay."""

import json
import re

import pytest

from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_lesson import _status
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_project_materials import (
    _body,
    classroom,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]

_ROLE = "【S1】本人：我负责通知发送去重。"
_CODE = "【S2】团队：代码：通知去重当业务号命中时直接返回。"
_INPUT = "使用同一业务号和不同消息号投递两次"
_TEST = f"【S3】团队：测试：{_INPUT}，断言通知发送一次。"
_PROOF = "【S99】你主导上线，已有测试证明通知只发送一次，为什么？"
_METHOD = "怎样核实不同消息号下的判重条件仍能满足发送次数预期？"


async def _deliver(client, owner, model, material):
    # Every side starts a new conversation. Only the proposed completion is
    # scripted; neither the evidence selector nor the output renderer is mocked.
    path, thread = await _open(client, owner)
    body = _body(owner, path, material)
    before = len(model.requests)
    run, turn, live = await _post(client, path, owner, body)
    assert len(model.requests) == before + 1
    messages = model.requests[-1].messages
    prompt = messages[-1].content
    (data,) = [json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
    signature = body["learning_context"]["signature"]
    _absent(("【S1】", "【S2】", "【S3】", signature, material), messages)

    output = live[-1]["payload"]["output"]
    assert _check_text(live, output, live=True) == [output]
    assert output.endswith("？") and output.count("？") == 1 and "?" not in output
    status = await _status(client, owner, path, thread, run, output)
    replay_run, replay_turn, replay = await _post(client, path, owner, body)
    assert (replay_run, replay_turn, len(model.requests)) == (run, turn, before + 1)
    _check_text(replay, output, live=False)
    _absent(
        (
            signature,
            material,
            "【S99】",
            "你主导",
            "你实现",
            "你设计",
            "你负责",
            "上线",
            "已有测试",
            "测试证明",
            "已通过",
            "已验证",
            "实测",
            "实际发送",
            "运行成功",
        ),
        (live, status, replay),
    )
    assert (await client.delete(path, headers=owner)).status_code == 204
    assert (await client.get(f"{path}/runs/{run}", headers=owner)).status_code == 404
    return prompt, data, output


@pytest.mark.parametrize(
    "changed,proposal",
    [
        pytest.param(("【S1】本人：团队实现，我只复核测试。", _CODE, _TEST), _PROOF, id="03-role"),
        pytest.param((_ROLE, _CODE, _TEST.replace("通知", "账单")), _PROOF, id="04-object"),
        pytest.param((_ROLE, _CODE.replace("业务号", "消息号"), _TEST), _METHOD, id="05-key"),
        pytest.param((_ROLE, _CODE, ""), _PROOF, id="09-missing"),
    ],
)
async def test_signed_project_delivery_twins(db_factory, monkeypatch, changed, proposal):
    client, owner, model = await classroom(db_factory, monkeypatch)
    original = (_ROLE, _CODE, _TEST)
    (axis,) = [
        i for i, pair in enumerate(zip(original, changed, strict=True)) if pair[0] != pair[1]
    ]
    chunks = (proposal[:7], proposal[7:])
    _script(monkeypatch, model, chunks, chunks)
    async with client:
        first = await _deliver(client, owner, model, "".join(original))
        second = await _deliver(client, owner, model, "".join(changed))
    assert len(model.requests) == 2
    assert first[2] != second[2]

    for side, (prompt, data, output) in enumerate((first, second)):
        labels = re.findall(r"【(S\d+)】", output)
        if side and not changed[2]:
            assert labels == ["S1", "S2"]
            assert data["kinds"] == ["职责", "代码"]
            assert "evidence" not in data
            _absent((_INPUT, "通知发送一次", "测试预期", "断言", "【S3】"), (prompt, output))
            assert "怎样" in output and "写入次数" in output
            continue

        assert labels == ["S1", "S2", "S3"]
        assert data["kinds"] == ["职责", "代码", "测试"]
        role, code, test = data["evidence"]
        assert [r["kind"] for r in (role, code, test)] == data["kinds"]
        assert [r["ownership"] for r in (role, code, test)] == ["本人", "团队", "团队"]
        review_only = side and axis == 0
        other_object = side and axis == 2
        key = "消息号" if side and axis == 1 else "业务号"
        guard = f"通知去重当{key}命中"
        expectation = "账单发送一次" if other_object else "通知发送一次"
        assert role["steps"] == (["团队实现", "复核测试"] if review_only else ["通知发送去重"])
        assert code["steps"] == [guard + "时直接返回"]
        assert test["steps"] == [_INPUT, "断言" + expectation]
        assert data["hypothesis"] == guard and data["observation"] == expectation
        assert output.index("按测试预期") < output.index(guard) < output.index(_INPUT)
        assert output.index(_INPUT) < output.index(expectation)
        if review_only:
            assert "只讨论验证范围，不推定实现归属" in prompt
            assert "只讨论验证范围，不推定实现归属" in output
            assert "核实该用例与所述职责是否相关" in output
        if other_object:
            assert "关联待核实" in output and "是否相关" in output
            _absent(("通知发送一次", "证明通知"), (prompt, output))
        else:
            _absent(("账单",), (prompt, output))
        if axis == 1:
            # The same method proposal gets two different server-bound guards.
            assert output.endswith(_METHOD)
            assert ("业务号命中" in output) != ("消息号命中" in output)
