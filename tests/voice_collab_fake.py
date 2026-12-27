"""Loopback-only fixtures for voice_local.py collaboration scenarios.

Use the last delivered panel state so browser resampling and silence do not
change the script. A cancelled question does not advance the sequence.
No shared turn counter, recordings, external model or stored transcripts.
"""

import hashlib
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from uuid import uuid4

from apps.api.voice_interview import InterviewQuestions
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.project_material import PROJECT_REQUEST, parse_material
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelUsage,
)
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.voice_fake import FakeProvider

_TURN = ContextVar[tuple[str, str]]("synthetic_panel_turn")
_TURNS = (
    ("开始面试。", "这次验收中你负责哪一步？"),
    ("我只核对了十二份交接单，主管负责审批。", "如何复核异常记录？"),
    ("我想重答上一题。", ""),
    ("更正，我只复核了三份交接单，审批由主管完成。", "如何确认交接时间？"),
    ("结束面试并复盘。", "把复核与审批分开说明。下次可用异常样本验证交接流程。"),
)
_CONTINUATION_TURNS = (
    _TURNS[0],
    ("审批由主管负责，我只核对了十二份交接单，我还没说完。", "请接着说。"),
    ("我接着说，我还复核了异常记录。", "你依据什么复核异常记录？"),
    ("结束面试并复盘。", "核对交接单和复核异常记录要与审批区分开。下次可举例说明复核依据。"),
)
_BRIEF = (
    "【S7】团队：消息重投采用业务编号去重。架构代称为示例甲。"
    "【S3】本人：负责缓存预热。【S2】本人：负责消息重投的去重回归测试。"
)
_MATERIAL_TURNS = (
    ("开始面试。", "【S7】你主导了示例甲吗？"),
    ("更正，我只负责核对监控告警是否漏报，重投方案是团队做的。", "如何核对告警是否漏报？"),
    ("结束面试并复盘。", "核对告警和设计方案的分工已说清。下次可以补充漏报的验证依据。"),
)
_GITHUB_BRIEF = (
    "【S1】本人：只负责缓存过期的回归验证，未参与底层实现。"
    "【S2】团队：代码：缓存过期时检查到期时间，当前时间大于等于到期时间时删除条目。"
    "【S3】团队：提交：缓存过期判断从大于改为大于等于。"
    "【S4】团队：PR：缓存过期评审要求补充恰好到期时的读取测试，断言读不到旧值。"
)
_BRIEFS = {"materials": _BRIEF, "github": _GITHUB_BRIEF}
# Leave both the opening and the corrected focus to the bounded project planner.
_GITHUB_TURNS = (
    ("开始面试。", "怎样验证？"),
    ("更正，我没参与缓存实现，我只负责复核监控告警。", "怎样验证？"),
    ("结束面试并复盘。", "下次补充一条可独立核实的记录，说明判断依据。"),
)
_SCENARIOS = {
    "retry": (_TURNS, (1, 2, 1, 2, 2)),
    "continuation": (_CONTINUATION_TURNS, (1, 1, 2, 2)),
    "materials": (_MATERIAL_TURNS, (1, 2, 2)),
    "github": (_GITHUB_TURNS, (1, 2, 2)),
}


class LocalQuestions(InterviewQuestions):
    def __init__(self, *, scenario="retry"):
        super().__init__()
        self.scenario = scenario

    def begin(self, grant):
        panel, cue = super().begin(grant)
        state = panel.practice
        if state is None:
            index = 0
        elif self.scenario in _BRIEFS:
            index = state.round
        elif self.scenario == "continuation":
            # An empty fragment still leaves the same question open.
            if state.partial is not None:
                index = 2
            else:
                index = 1 if state.round == 1 else 3
        elif state.retrying:
            index = 3
        elif state.answers and "三份交接单" in state.answers[-1].response:
            index = 4
        else:
            index = state.round
        turns, _ = _SCENARIOS[self.scenario]
        _TURN.set(turns[index])
        return panel, cue


class PracticeProvider(FakeProvider):
    async def recognize(self, frames, usage):
        self.text, self.answer = _TURN.get()
        return await super().recognize(frames, usage)


class TextProvider:
    async def stream_resolved(self, context, plan, request):
        # Let the real planner resolve any explicitly supplied chart data.
        # Other negotiated requests exercise the missing-view path.
        task = request.messages[-1].content or ""
        if task.startswith(PROJECT_REQUEST):
            answer = "A"
        elif "线程池" in task:
            answer = "这一步提交前，队列还剩多少空位？"
        elif "消费者" in task:
            answer = "退出时，哪条记录已经随本地事务提交？"
        elif "东区" in task and "西区" in task:
            answer = "东区库存为 9，西区为 2，东区多 7。"
        elif "饼图" in task:
            answer = "可以用各项数量除以总量来计算占比。"
        elif "learning_facts.profile" in task:
            answer = "已收到本轮授权的学习画像。建议先独立尝试一道到期题，再检查边界条件。"
        else:
            answer = "建议先用一个小例子核对每一步的结果。"
        usage = ModelUsage(input_tokens=8, output_tokens=4, total_tokens=12, cached_tokens=0)
        yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=answer)
        yield ModelStreamEvent(ModelStreamEventType.USAGE, usage=usage)
        yield ModelStreamEvent(
            ModelStreamEventType.COMPLETED,
            response=ModelResponse(
                content=answer, provider="fake", model="voice-fake", usage=usage
            ),
        )


def install(app, *, scenario="retry"):
    original = app.router.lifespan_context

    @asynccontextmanager
    async def local_providers(application):
        async with original(application) as state:
            factory = application.state.db_session_factory
            application.state.voice_questions = LocalQuestions(scenario=scenario)
            application.state.voice_provider_factory = PracticeProvider
            application.state.coach_run_service = AgentRunService(
                factory,
                model_gateway_factory=lambda _: TextProvider(),
                thread_context_provider=SqlAlchemyThreadContextProvider(factory),
                **run_policies(),
            )
            yield state

    app.router.lifespan_context = local_providers


def _signed_frame(key, subject, conversation, request, frame, scope_digest):
    now = int(time.time())
    proof = dict(issued_at=now, expires_at=now + 60, scope_digest=scope_digest)
    payload = dict(
        **proof, subject_id=subject, conversation_id=conversation, request_key=request, frame=frame
    )
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    proof["signature"] = hmac.new(
        key.encode(), b"coach-voice-material-v1\n" + raw.encode(), hashlib.sha256
    ).hexdigest()
    return dict(frame, proof=proof)


def _project_request(key, subject, conversation, *, material=_BRIEF, scope_digest=None):
    token = uuid4().hex
    now = int(time.time())
    grant = dict(
        subject_id=subject,
        conversation_id=conversation,
        client_token=token,
        issued_at=now,
        expires_at=now + 60,
        facts={"project": {"material": material}},
    )
    if scope_digest:
        grant["facts"]["project"]["scope_digest"] = scope_digest
    raw = json.dumps(grant, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    grant["signature"] = hmac.new(
        key.encode(), b"coach-learning-v1\n" + raw.encode(), hashlib.sha256
    ).hexdigest()
    return dict(input_text=PROJECT_REQUEST, client_token=token, learning_context=grant)


def _check_github_opening(answer, *, cited=False):
    from scripts.voice_local import check

    if cited:
        check(
            re.fullmatch(r"【S1】【S2】【S3】【S4】[^【】]+", answer),
            "code, commit and PR citations",
        )
    check(
        re.search("到期|过期", answer)
        and re.search("恰好|刚好|正好|瞬间|等于|相等|边界|临界", answer)
        and answer.endswith(("？", "?")),
        "expiry boundary question",
    )


def _check_repository_choice(client, path):
    from scripts.voice_local import check

    url = path + "/repository-choice"
    first = dict(code="R01", language="python", size=2, recent=1, commits=3, tests=2, prs=2)
    second = dict(code="R02", language="go", size=3, recent=3, commits=2)
    snapshot = dict(expires_at=int(time.time()) + 90, candidates=[second, first])
    chosen = client.post(url, json=snapshot)
    check(
        chosen.status_code == 200
        and chosen.json() == dict(decision="recommend", candidate="R01", reason="evidence")
        and chosen.headers.get("cache-control") == "no-store",
        "anonymous recommendation",
    )
    snapshot["candidates"] = [first, {**first, "code": "R02"}]
    check(
        client.post(url, json=snapshot).json()
        == dict(decision="clarify", candidate=None, reason="ambiguous"),
        "ambiguous recommendation",
    )


def check_collaboration(info, *, scenario="retry"):
    """Check actual HTTP and WS projections before handing the lab to the site."""
    import httpx
    from websockets.sync.client import connect

    from scripts.voice_local import check

    material = _BRIEFS.get(scenario, "")
    digest = (
        hashlib.sha256(b"synthetic/repo/revision").hexdigest() if scenario == "github" else None
    )
    headers = {"Authorization": "Bearer " + info["token"], "X-Coach-Subject": str(uuid4())}
    path = "/api/v1/coach/conversations/" + str(uuid4())
    with httpx.Client(
        base_url=info["base_url"], headers=headers, trust_env=False, timeout=25
    ) as client:
        check(client.put(path).status_code == 200, "bind")
        try:
            if scenario == "github":
                _check_repository_choice(client, path)
            for text, status in (
                ("请用柱状图展示库存：东区9，西区2。", "delivered"),
                ("请用饼图展示甲乙的占比。", "unsupported"),
            ):
                body = dict(
                    input_text=text, client_token=uuid4().hex, presentation="interactive-v1"
                )
                response = client.post(path + "/turns/stream", json=body)
                check("event: run.completed" in response.text, "text completion")
                run = response.headers["x-agenthub-run-id"]
                detail = client.get(path + "/runs/" + run).json()
                check(detail.get("presentation_status") == status, "status " + status)
                check(bool(detail.get("interactive_view")) == (status == "delivered"), "view")
                check(bool(detail.get("final_output")), "prose")
            if material:
                body = _project_request(
                    info["learning_key"],
                    headers["X-Coach-Subject"],
                    path.rsplit("/", 1)[1],
                    material=material,
                    scope_digest=digest,
                )
                response = client.post(path + "/turns/stream", json=body)
                check("event: run.completed" in response.text, "signed project completion")
                run = response.headers["x-agenthub-run-id"]
                detail = client.get(path + "/runs/" + run).json()
                answer = detail.get("final_output", "")
                if scenario == "github":
                    _check_github_opening(answer, cited=True)
                    public = response.text + str(detail)
                    check(
                        all(source.fact not in public for source in parse_material(material)),
                        "private source",
                    )
                else:
                    check(
                        answer.startswith("【S7】【S2】") and "重投" in answer, "project citations"
                    )
                    check("【S3】" not in answer, "unrelated source")
                    check("示例甲" not in response.text + str(detail), "private source")
        finally:
            check(client.delete(path).status_code == 204, "text cleanup")
        path = "/api/v1/coach/conversations/" + str(uuid4())
        check(client.put(path).status_code == 200, "voice bind")
        try:
            turns, rounds = _SCENARIOS[scenario]
            continuation = scenario == "continuation"
            for index, (number, turn) in enumerate(zip(rounds, turns, strict=True)):
                finished = index == len(rounds) - 1
                waiting = continuation and index == 1
                request = uuid4().hex
                with connect(
                    info["ws_url"] + path + "/voice",
                    additional_headers={**headers, "X-Voice-Request": request},
                    proxy=None,
                ) as ws:
                    check(json.loads(ws.recv(timeout=15))["type"] == "ready", "ready")
                    frame = dict(
                        type="interview",
                        consent=True,
                        style="project",
                        role="后端开发" if material else "质检员",
                        material=material,
                    )
                    if digest:
                        frame = _signed_frame(
                            info["voice_source_key"],
                            headers["X-Coach-Subject"],
                            path.rsplit("/", 1)[1],
                            request,
                            frame,
                            digest,
                        )
                    ws.send(json.dumps(frame))
                    # At least 100 ms total, with distinct packet boundaries.
                    for _ in range(2):
                        ws.send(b"\x08\x00" * (800 + index * 100))
                    ws.send('{"type":"commit"}')
                    received_audio = False
                    transcript = answer = ""
                    while True:
                        message = ws.recv(timeout=15)
                        if isinstance(message, bytes):
                            # The socket proves delivery only. No playback is performed here.
                            received_audio = received_audio or bool(message)
                            continue
                        event = json.loads(message)
                        check(event["type"] in ("transcript", "answer", "done"), "voice response")
                        if event["type"] == "transcript":
                            transcript = event["text"]
                        elif event["type"] == "answer":
                            answer = event["text"]
                            if continuation and index < 2:
                                check(answer == turn[1], "unexpected early feedback")
                        else:
                            break
                    progress = event["practice"]
                    check(transcript == turn[0], "transcript")
                    check(received_audio and answer and answer == event["text"], "delivery")
                    check(progress["finished"] is finished, "practice")
                    check(progress["round"] == number, "round")
                    if waiting:
                        check(progress.get("continuing") is True, "waiting")
                        check(progress["evidence"] == 0, "unfinished answer")
                    else:
                        check("continuing" not in progress, "unexpected continuation")
                    if index == 0:
                        original = answer
                    if scenario == "retry" and index == 2:
                        check(answer == original and not progress["evidence"], "retry")
                    if scenario == "materials":
                        check("【" not in answer and "示例甲" not in answer, "spoken source")
                        if index == 0:
                            check("重投" in answer, "project question")
                        elif index == 1:
                            check("重投" not in answer and "告警" in answer, "correction")
                    if scenario == "github":
                        check(not re.search(r"【|[Ss]\s*\d", answer), "spoken source")
                        if index == 0:
                            _check_github_opening(answer)
                        else:
                            check(not re.search("缓存|过期|到期", answer), "withdrawn topic")
                            if index == 1:
                                check("告警" in answer, "corrected task")
                    check(("review" in progress) == finished, "review presence")
            check(progress["review"] == dict(scope="latest", answered=1, rounds=[1]), "review")
        finally:
            check(client.delete(path).status_code == 204, "voice cleanup")
