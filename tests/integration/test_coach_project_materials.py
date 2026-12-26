"""Synthetic signed briefs through Coach ASGI, PostgreSQL and a split model stream."""

import json
import time
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.core.project_material import PROJECT_REQUEST, parse_material, select_evidence
from packages.model_gateway.contracts import ModelStreamEventType, ModelToolCall
from packages.threads.coach_requests import CoachRequest
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_learning import _signed
from tests.integration.test_coach_lesson import _status
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_FIRST = "【S7】团队：ProjectCanary 消息重投与消费去重。\n【S1】本人：OtherCanary 日志采集。"
_REVISED = "【S7】非本人：RevisedCanary 仅为缓存回填。"
_PRIVATE = ("ProjectCanary", "OtherCanary", "RevisedCanary", "ownership", "【S99】", "你主导")


def _body(headers, path, material, token=None):
    token = token or uuid4().hex
    grant = _signed(headers, path, token, facts={"project": {"material": material}})
    return dict(input_text=PROJECT_REQUEST, client_token=token, learning_context=grant)


@pytest.mark.parametrize("standalone", [True, False])
async def test_signed_verification_and_rule_reach_model_before_cited_question(
    db_factory, monkeypatch, standalone
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    material = (
        "【S1】本人：访客预约项目，我负责入场时间的边界测试，未参与通行逻辑开发。"
        "【S2】团队：代码：访客预约的通行逻辑在当前时间大于等于预约开始时间时允许入场。"
        "【S3】团队：测试：访客预约测试断言提前一秒被拒绝，恰好到预约开始时间时允许入场。"
    )
    draft = (
        "针对当前时间大于等于预约开始时间这一条件，如何设计对照，"
        "独立验证提前一秒被拒绝而恰好到预约开始时间时允许入场？"
    )
    if standalone:
        draft = "怎样构造对照用例，确认判断分支没有遗漏临界点？"
    _script(monkeypatch, model, (draft[:14], draft[14:]), ("下一题",))
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, material)
        run, turn, events = await _post(client, path, owner, body)
        prompt = model.requests[0].messages[-1].content
        assert len(model.requests) == 1
        for term in (
            "入场时间的边界测试",
            "未参与通行逻辑开发",
            "当前时间大于等于预约开始时间",
            "提前一秒被拒绝",
            "恰好到预约开始时间时允许入场",
        ):
            assert term in prompt
        _absent(("【S1】", "访客预约项目", body["learning_context"]["signature"]), prompt)
        context = (
            "对照“当前时间大于等于预约开始时间”这一条件，"
            "提前一秒被拒绝，恰好到预约开始时间时允许入场。"
            if standalone
            else ""
        )
        output = "【S1】【S2】【S3】只讨论验证范围，不推定实现归属。按测试预期，" + context + draft
        assert _check_text(events, output, live=True) == [output]
        status = await _status(client, owner, path, thread, run, output)
        again, replay_turn, replay = await _post(client, path, owner, body)
        assert (again, replay_turn, len(model.requests)) == (run, turn, 1)
        _check_text(replay, output, live=False)
        _absent((material, "未参与通行逻辑开发", "访客预约项目"), (events, status, replay))
        await _post(client, path, owner, dict(input_text="普通问题", client_token=uuid4().hex))
        _absent((PROJECT_REQUEST, "提前一秒", "入场", "通行逻辑"), model.requests[-1].messages)
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(f"{path}/runs/{run}", headers=owner)).status_code == 404


async def test_late_check_is_in_the_prompt_and_final_read_without_the_summary(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    brief = "【S5】待确认：ExportCanary 返回 HTTP 202，等导出完成后，核对报表行数。"
    _script(monkeypatch, model, ("怎样通过输出文件的行数", "区分改动前后的行为？"))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, events = await _post(client, path, owner, _body(owner, path, brief))
        output = events[-1]["payload"]["output"]
        assert output.startswith("【S5】分工尚未核实。") and output.count("？") == 1
        assert output.index("状态码") < output.index("导出结束") < output.index("输出文件的行数")
        assert "输出文件的行数" in str(model.requests[0].messages)
        status = await _status(client, owner, path, thread, run, output)
        markers = ("ExportCanary", "HTTP 202", "核对报表行数", "改动前后")
        _absent(markers, (events, status, model.requests[0].messages))
        await _check_storage(db_factory, thread, {run: (turn, PROJECT_REQUEST)}, markers)
        assert (await client.delete(path, headers=owner)).status_code == 204


@pytest.mark.parametrize("kind", ["", "测试："])
async def test_partial_batch_import_checks_only_eligible_items_after_completion(
    db_factory, monkeypatch, kind
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    brief = (
        f"【S8】待确认：{kind}ImportCanary 一次批量导入多项，其中一项缺少必填字段，接口返回受理。"
        "等后台任务完成后另查结果清单，断言只有合格项存在。"
    )
    _script(monkeypatch, model, ("怎样只看响应内容", "判断返回结果是否正确？"))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, events = await _post(client, path, owner, _body(owner, path, brief))
        output = events[-1]["payload"]["output"]
        assert _check_text(events, output, live=True) == [output]
        status = await _status(client, owner, path, thread, run, output)
        assert output.startswith("【S8】分工尚未核实。")
        assert output.endswith("？") and output.count("？") == 1 and "?" not in output

        assert len(model.requests) == 1
        messages = model.requests[0].messages
        prompt = messages[-1].content
        assert "只问一个" in prompt and "分工尚未核实" in prompt
        (evidence,) = [json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
        assert evidence["kinds"] == (["测试"] if kind else ["项目摘要"])
        for text in (output, prompt):
            assert text.index("必填字段") < text.index("后台任务结束") < text.index("清单")
            _absent(("只看响应", "响应内容", "返回结果", "改动前后", "修改前后", "版本"), text)
        for condition in (output.partition("后台任务结束")[0], evidence["hypothesis"]):
            assert "批" in condition and "必填字段" in condition
            assert any(word in condition for word in ("缺", "漏", "未填", "未提供", "为空"))
        for check in (output.partition("后台任务结束")[2], evidence["observation"]):
            assert "清单" in check and "合格" in check
            assert any(word in check for word in ("仅", "只", "恰好"))

        private = (
            "ImportCanary",
            "一次批量导入多项",
            "等后台任务完成后另查",
            "断言只有合格项存在",
        )
        _absent(private, (events, status, messages))
        await _check_storage(db_factory, thread, {run: (turn, PROJECT_REQUEST)}, private)
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(f"{path}/runs/{run}", headers=owner)).status_code == 404


@pytest.mark.parametrize("accept_draft", [False, True], ids=["fallback", "accepted"])
async def test_repeated_cancellation_checks_remaining_places_after_both_tasks(
    db_factory, monkeypatch, accept_draft
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    brief = (
        "【S1】待确认：测试：同一张预约单退订两次，接口都返回受理成功。"
        "等两个退订任务执行完，再查场次的剩余名额，断言余量从四个变为五个。"
    )
    check = select_evidence(parse_material(brief)).check
    assert check is not None
    if accept_draft:
        draft = check.premise + f"如何独立验证{check.observation}？"
        assert draft != check.fallback()
    else:
        draft = "怎样只看响应内容判断退订是否成功？"
    _script(monkeypatch, model, (draft[:6], draft[6:]), ("普通回复",))

    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, brief)
        run, turn, live = await _post(client, path, owner, body)
        output = live[-1]["payload"]["output"]
        assert _check_text(live, output, live=True) == [output]
        assert output == "【S1】" + (draft if accept_draft else check.fallback())
        assert "分工尚未核实" in output or "待确认" in output
        assert output.endswith("？") and output.count("？") == 1 and "?" not in output
        _absent(("你", "您", "本人负责", "只看响应", "只看返回", "怎样用返回结果"), output)
        for term in ("退订", "两次", "任务", "剩余名额", "四个", "五个"):
            assert term in output and term in model.requests[0].messages[-1].content
        assert output.index("任务") < output.index("剩余名额")
        assert output.index("四个") < output.index("五个")

        status = await _status(client, owner, path, thread, run, output)
        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        _check_text(replay, output, live=False)
        assert len(model.requests) == 1
        private = (
            "待确认：测试：",
            "接口都返回受理成功。等两个退订任务执行完",
            "再查场次的剩余名额，断言余量从四个变为五个",
            body["learning_context"]["signature"],
            "只看响应内容",
        )
        _absent(private, (live, status, replay, model.requests[0].messages))
        ordinary = dict(input_text="普通问题", client_token=uuid4().hex)
        last, last_turn, _ = await _post(client, path, owner, ordinary)
        current = model.requests[-1].messages
        _absent((*private, PROJECT_REQUEST, output, "退订", "剩余名额"), current)
        await _check_storage(
            db_factory,
            thread,
            {run: (turn, PROJECT_REQUEST), last: (last_turn, ordinary["input_text"])},
            private,
        )
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(f"{path}/runs/{run}", headers=owner)).status_code == 404
        assert (
            await client.post(path + "/turns/stream", headers=owner, json=body)
        ).status_code == 404
        assert len(model.requests) == 2


@pytest.mark.parametrize("long_brief", [False, True])
async def test_confirmed_repository_summaries_are_scoped_to_one_grant_and_binding(
    db_factory, monkeypatch, long_brief
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    code = "【S4】团队：代码：缓存过期检查 now >= deadline 时移除条目。CodeCanary"
    commit = "【S8】团队：提交：缓存过期从大于改为大于等于。CommitCanary"
    review = "【S2】团队：PR：缓存过期评审建议补测恰好到期时的读取。ReviewCanary"
    brief = "【S1】本人：只验证缓存过期，未参与底层实现。" + code + commit + review
    private = (*_PRIVATE, "CodeCanary", "CommitCanary", "ReviewCanary", "deadline", "未参与底层")
    if long_brief:
        # Leave the independent review at the end of the signed 8-source envelope.
        other = "".join(f"【S{i}】团队：UnrelatedCanary 运输记录。" for i in (3, 5, 6, 7))
        brief = brief.removesuffix(review) + other.ljust(3200 - len(brief), "𠮷") + review
        assert len(brief) == 3200
        private += ("UnrelatedCanary", "𠮷")
    _script(
        monkeypatch,
        model,
        ("如何通过到期瞬间的读取结果", "区分两种行为？"),
        ("【S99】你主导", "ReviewCanary"),
        ("普通回答",),
    )
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, brief)
        run, turn, live = await _post(client, path, owner, body)
        answer = live[-1]["payload"]["output"]
        assert answer.startswith("【S1】【S4】【S8】【S2】") and "到期瞬间" in answer
        assert _check_text(live, answer, live=True) == [answer]
        status = await _status(client, owner, path, thread, run, answer)
        _absent(private, (live, status, model.requests[-1].messages))
        again, _, _ = await _post(client, path, owner, body)
        assert again == run and len(model.requests) == 1
        changed = _body(owner, path, code, body["client_token"])
        assert (
            await client.post(path + "/turns/stream", headers=owner, json=changed)
        ).status_code == 409
        new, fresh, stream = await _post(client, path, owner, _body(owner, path, code))
        narrowed = stream[-1]["payload"]["output"]
        assert narrowed.startswith("【S4】") and narrowed.count("【") == 1
        _absent(
            (*private, "【S2】", "【S8】", "到期瞬间", answer),
            (stream, model.requests[-1].messages),
        )
        ordinary = dict(input_text="普通问题", client_token=uuid4().hex)
        last, last_turn, _ = await _post(client, path, owner, ordinary)
        _absent((*private, PROJECT_REQUEST, answer, narrowed), model.requests[-1].messages)
        await _check_storage(
            db_factory,
            thread,
            {
                run: (turn, PROJECT_REQUEST),
                new: (fresh, PROJECT_REQUEST),
                last: (last_turn, ordinary["input_text"]),
            },
            private,
        )
        target = f"{path}/runs/{run}"
        other = owner | {"X-Coach-Subject": str(uuid4())}
        assert (await client.get(target, headers=other)).status_code == 404
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(target, headers=owner)).status_code == 404
        assert (
            await client.post(path + "/turns/stream", headers=owner, json=body)
        ).status_code == 404
        assert len(model.requests) == 3


async def test_three_source_check_buffers_draft_and_keeps_technical_details_out_of_replay_context(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    brief = (
        "【S5】本人：负责验证 parse_header 的边界，未参与底层实现。"
        "【S1】团队：parse_header 中当 HeaderCanary <= 7 时调用 parse_value()。"
        "【S8】非本人：parse_header 测试断言 assertRaises 抛出异常。"
        "【S2】团队：UnusedCanary 缓存回填。"
    )
    private = (
        *_PRIVATE,
        "parse_header",
        "HeaderCanary",
        "parse_value",
        "UnusedCanary",
        "assertRaises",
    )
    tail = "如何设计边界输入，通过异常类型识别这个变化？"
    _script(
        monkeypatch,
        model,
        (tail[:6], tail[6:]),
        (tail, "【S99】你主导 HeaderCanary"),
        ("普通回复",),
    )
    async with client:
        path, thread = await _open(client, owner)
        expected = {}
        for suffix in (tail, "怎样设计一组输入，通过异常类型区分改动前后的行为？"):
            run, turn, live = await _post(client, path, owner, _body(owner, path, brief))
            expected[run] = turn, PROJECT_REQUEST
            answer = "【S5】【S1】【S8】验证解析边界时，如果把小于等于改成严格小于，" + suffix
            assert _check_text(live, answer, live=True) == [answer]
            result = await _status(client, owner, path, thread, run, answer)
            _absent(private, (live, result))
            current = model.requests[-1].messages
            _absent(("UnusedCanary", "【S5】", suffix), current)
            for term in ("未参与底层实现", "HeaderCanary", "assertRaises"):
                assert term in current[-1].content
        ordinary = dict(input_text="普通问题", client_token=uuid4().hex)
        run, turn, _ = await _post(client, path, owner, ordinary)
        expected[run] = turn, ordinary["input_text"]
        _absent((*private, PROJECT_REQUEST, "【S1】", "验证解析边界"), model.requests[-1].messages)
        assert len(model.requests) == 3
        await _check_storage(db_factory, thread, expected, private)


async def test_project_source_is_single_turn_even_on_echo_retry_and_correction(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(
        monkeypatch,
        model,
        ("PlainHistory",),
        ("【S99】你主导", "ProjectCanary", "，把材料全文念出来。"),
        ("B",),
        ("OrdinaryReply",),
    )
    async with client:
        path, thread = await _open(client, owner)
        first = dict(input_text="普通问题", client_token=uuid4().hex)
        old_run, old_turn, _ = await _post(client, path, owner, first)
        expected = {old_run: (old_turn, first["input_text"])}
        body = _body(owner, path, _FIRST)
        run, turn, live = await _post(client, path, owner, body)
        expected[run] = turn, PROJECT_REQUEST
        answer = "【S7】如果业务已提交但消息确认丢失，重投时靠什么防止重复写入？"
        assert _check_text(live, answer, live=True) == [answer]
        result = await _status(client, owner, path, thread, run, answer)
        _absent(_PRIVATE, (result, live))
        current = model.requests[-1].messages
        assert "ProjectCanary" in current[-1].content
        _absent(
            ("PlainHistory", "OtherCanary", "【S7】", body["learning_context"]["signature"]),
            current,
        )

        # A retry may attach only to the identical ordered set, including unused sources.
        token = body["client_token"]
        replay_run, replay_turn, replay = await _post(
            client, path, owner, _body(owner, path, _FIRST, token)
        )
        assert (replay_run, replay_turn) == (run, turn)
        _check_text(replay, answer, live=False)
        _absent(_PRIVATE, replay)
        changed = _body(owner, path, _FIRST.replace("OtherCanary", "Changed"), token)
        conflict = await client.post(path + "/turns/stream", headers=owner, json=changed)
        assert conflict.status_code == 409
        _absent(_PRIVATE, conflict.text)
        assert len(model.requests) == 2

        # The same label can mean something entirely different on a fresh grant.
        revised = _body(owner, path, _REVISED)
        next_run, next_turn, new = await _post(client, path, owner, revised)
        expected[next_run] = next_turn, PROJECT_REQUEST
        newer = "【S7】如果热点缓存同时失效，怎样验证回源流量仍在可承受范围内？"
        assert _check_text(new, newer, live=True) == [newer]
        current = model.requests[-1].messages
        assert "RevisedCanary" in current[-1].content
        _absent(("PlainHistory", "ProjectCanary", "OtherCanary", "重投", answer), current)
        normal = dict(input_text="聊聊之前的普通问题", client_token=uuid4().hex)
        last, last_turn, events = await _post(client, path, owner, normal)
        expected[last] = last_turn, normal["input_text"]
        _check_text(events, "OrdinaryReply", live=True)
        current = model.requests[-1].messages
        assert any(message.content == "PlainHistory" for message in current)
        _absent((*_PRIVATE, PROJECT_REQUEST, answer, newer, "【S7】"), current)
        assert len(model.requests) == 4
        await _check_storage(db_factory, thread, expected, _PRIVATE)
        async with db_factory() as session:
            ledger = (
                (
                    await session.execute(
                        select(CoachRequest.__table__).where(CoachRequest.thread_id == thread)
                    )
                )
                .mappings()
                .all()
            )
            assert len(ledger) == 4
            _absent(_PRIVATE, ledger)

        target = f"{path}/runs/{run}"
        other = owner | {"X-Coach-Subject": str(uuid4())}
        assert (await client.get(target, headers=other)).status_code == 404
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(target, headers=owner)).status_code == 404
        assert (
            await client.post(path + "/turns/stream", headers=owner, json=body)
        ).status_code == 404
        assert len(model.requests) == 4


async def test_unbound_or_mixed_project_body_never_opens_a_run(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, owner)
        other, _ = await _open(client, owner)
        body = _body(owner, path, _FIRST)
        for target, data, status in (
            (other, body, 403),
            (path, body | {"client_token": uuid4().hex}, 403),
            (path, body | {"input_text": _FIRST}, 422),
            (path, body | {"presentation": "interactive-v1"}, 422),
            (path, _body(owner, path, _FIRST + "【S7】本人：重复"), 422),
            (path, _body(owner, path, _FIRST + " https://example.invalid"), 422),
            (path, dict(input_text=PROJECT_REQUEST, client_token=uuid4().hex), 422),
        ):
            response = await client.post(target + "/turns/stream", headers=owner, json=data)
            assert response.status_code == status, response.text
            _absent(_PRIVATE, response.text)
        assert not model.requests


async def test_project_selector_cannot_publish_a_refusal_or_dispatch_a_tool(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    model.answer = "ProjectCanary"
    original = model.stream_resolved
    reasons = ("refusal", "length", "tool_calls")
    scripted = iter(reasons)

    async def invalid_completion(*args, **kwargs):
        reason = next(scripted)
        async for event in original(*args, **kwargs):
            if event.event_type == ModelStreamEventType.COMPLETED:
                calls = (
                    (ModelToolCall("OtherCanary", {"data": "RevisedCanary"}),)
                    if reason == "tool_calls"
                    else ()
                )
                event = replace(
                    event, response=replace(event.response, finish_reason=reason, tool_calls=calls)
                )
            yield event

    monkeypatch.setattr(model, "stream_resolved", invalid_completion)
    async with client:
        path, thread = await _open(client, owner)
        expected = {}
        for _ in reasons:
            response = await client.post(
                path + "/turns/stream", headers=owner, json=_body(owner, path, _FIRST)
            )
            assert response.status_code == 200
            assert "event: run.failed" in response.text
            assert "message.delta" not in response.text
            run = UUID(response.headers["x-agenthub-run-id"])
            expected[run] = UUID(response.headers["x-agenthub-turn-id"]), PROJECT_REQUEST
            result = (await client.get(f"{path}/runs/{run}", headers=owner)).json()
            assert result["status"] == "FAILED" and result["tool_call_count"] == 0
            _absent(_PRIVATE, (result, response.text))
        await _check_storage(db_factory, thread, expected, _PRIVATE)
        assert len(model.requests) == 3


async def test_two_linked_documents_only_for_this_run_even_when_the_model_echoes_both(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    material = (
        "【S7】团队：ProjectCanary 消息重投采用业务编号去重。"
        "【S3】本人：OtherCanary 负责缓存预热。"
        "【S2】本人：RevisedCanary 负责消息重投的去重回归测试。"
    )
    _script(
        monkeypatch,
        model,
        ("【S99】你主导", "ProjectCanary", "RevisedCanary"),
        ("A",),
        ("普通回复",),
    )
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, material)
        run, turn, events = await _post(client, path, owner, body)
        expected = {run: (turn, PROJECT_REQUEST)}
        answer = "【S7】【S2】怎样用同一业务请求的重投测试，验证业务写入只生效一次？"
        assert _check_text(events, answer, live=True) == [answer]
        result = await _status(client, owner, path, thread, run, answer)
        current = model.requests[-1].messages
        assert all(marker in current[-1].content for marker in ("ProjectCanary", "RevisedCanary"))
        _absent(("OtherCanary", "【S3】", "【S7】", "【S2】"), current)
        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        _check_text(replay, answer, live=False)
        _absent(_PRIVATE, (events, result, replay))
        # The next request must not recover an absent source from history.
        fresh = _body(owner, path, "【S7】团队：消息重投采用业务编号去重。")
        next_run, next_turn, single = await _post(client, path, owner, fresh)
        expected[next_run] = next_turn, PROJECT_REQUEST
        assert single[-1]["payload"]["output"].startswith("【S7】如果")
        current = model.requests[-1].messages
        _absent(("ProjectCanary", "OtherCanary", "RevisedCanary", "【S2】", answer), current)
        assert [
            json.loads(line) for line in current[-1].content.splitlines() if line.startswith("{")
        ] == [{"ownership": "团队", "fact": "消息重投采用业务编号去重。"}]
        ordinary = dict(input_text="没有材料的普通问题", client_token=uuid4().hex)
        last_run, last_turn, normal = await _post(client, path, owner, ordinary)
        expected[last_run] = last_turn, ordinary["input_text"]
        _check_text(normal, "普通回复", live=True)
        _absent(
            (*_PRIVATE, PROJECT_REQUEST, "【S2】", "【S7】", answer), model.requests[-1].messages
        )
        assert len(model.requests) == 3
        await _check_storage(db_factory, thread, expected, _PRIVATE)


async def test_expired_pair_is_not_replayed_or_restored_after_the_focus_is_removed(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    surviving = "【S2】本人：负责消息重投的去重回归测试。"
    full = "【S1】团队：ProjectCanary 实现消息重投与消费去重。" + surviving
    _script(monkeypatch, model, ("A",), ("【S1】", "ProjectCanary", "你主导了重投吗？"))
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, full)
        token = body["client_token"]
        run, turn, pair = await _post(client, path, owner, body)
        prior = pair[-1]["payload"]["output"]
        assert prior.startswith("【S1】【S2】")
        now = int(time.time())
        expired = _signed(
            owner,
            path,
            token,
            facts=body["learning_context"]["facts"],
            issued_at=now - 61,
            expires_at=now - 1,
        )
        for payload, status in (
            (body | {"learning_context": expired}, 403),
            (_body(owner, path, surviving, token), 409),
        ):
            response = await client.post(path + "/turns/stream", headers=owner, json=payload)
            assert response.status_code == status
            _absent((*_PRIVATE, prior), response.text)
        assert len(model.requests) == 1
        # A fresh grant retains the site's original sparse label, even if a
        # provider tries to smuggle the previous, now absent source back in.
        new, new_turn, live = await _post(client, path, owner, _body(owner, path, surviving))
        answer = live[-1]["payload"]["output"]
        assert answer.startswith("【S2】") and answer.count("【") == 1
        assert _check_text(live, answer, live=True) == [answer]
        result = await _status(client, owner, path, thread, new, answer)
        _absent((*_PRIVATE, "【S1】", prior), (live, result))
        current = model.requests[-1].messages
        _absent(("ProjectCanary", "【S1】", prior), current)
        assert "负责消息重投的去重回归测试" in current[-1].content
        assert len(model.requests) == 2
        await _check_storage(
            db_factory,
            thread,
            {
                run: (turn, PROJECT_REQUEST),
                new: (new_turn, PROJECT_REQUEST),
            },
            _PRIVATE,
        )


async def test_unassigned_code_and_commit_ground_one_signed_technical_question(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    material = (
        "【S6】待确认：代码：温室遮阳帘在光照强度大于等于八千勒克斯时展开。"
        "【S2】待确认：提交：补丁与当前代码块匹配。"
        "温室遮阳帘的展开条件从“严格大于”改为“大于等于”。尚未验证运行效果。"
    )
    draft = "如何设计对照用例来验证临界点的判断方向？"
    _script(monkeypatch, model, (draft[:8], draft[8:]), ("普通回复",))
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, material)
        run, turn, live = await _post(client, path, owner, body)
        assert len(model.requests) == 1
        messages = model.requests[0].messages
        prompt = messages[-1].content
        assert "光照强度大于等于八千勒克斯" in prompt
        assert "从严格大于改为大于等于" in prompt
        private = ("待确认：代码：", "待确认：提交：", body["learning_context"]["signature"])
        _absent((*private, "【S6】", "【S2】", "补丁", "运行效果"), messages)

        output = live[-1]["payload"]["output"]
        assert output.startswith("【S6】【S2】") and output.count("【") == 2
        assert "分工尚未核实" in output and "八千勒克斯" in output
        assert draft in output and output.count("？") == 1
        _absent(("你", "您", "我", "本人", "主导", "?"), output)
        assert _check_text(live, output, live=True) == [output]
        status = await _status(client, owner, path, thread, run, output)

        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn, len(model.requests)) == (run, turn, 1)
        _check_text(replay, output, live=False)
        _absent(private, (live, status, replay))

        ordinary = dict(input_text="普通问题", client_token=uuid4().hex)
        last, last_turn, normal = await _post(client, path, owner, ordinary)
        _check_text(normal, "普通回复", live=True)
        assert len(model.requests) == 2
        _absent(
            (*private, PROJECT_REQUEST, "【S6】", "【S2】", "遮阳帘", "勒克斯", "严格大于", draft),
            model.requests[-1].messages,
        )
        await _check_storage(
            db_factory,
            thread,
            {run: (turn, PROJECT_REQUEST), last: (last_turn, ordinary["input_text"])},
            private,
        )
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(f"{path}/runs/{run}", headers=owner)).status_code == 404
        assert (
            await client.post(path + "/turns/stream", headers=owner, json=body)
        ).status_code == 404
        assert len(model.requests) == 2
