"""Offline checks for the synthetic GitHub scenario. No listener or database."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.coach_grant import verify_learning
from apps.api.coach_input import CoachTurn
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    parse_material,
    select_evidence,
    selection_task,
)
from packages.voice import practice
from packages.voice.contracts import Usage
from packages.voice.practice_turn import PracticeTurn
from scripts.voice_local import _lab_endpoints, _parser
from tests.voice_collab_fake import (
    _BRIEF,
    _BRIEFS,
    _SCENARIOS,
    LocalQuestions,
    PracticeProvider,
    TextProvider,
    _check_github_opening,
    _project_request,
)


def test_github_flag_is_exclusive():
    parser = _parser()
    assert parser.parse_args(["--collab-github"]).collab == "github"
    assert parser.parse_args(["--collab-materials"]).collab == "materials"
    assert parser.parse_args([]).collab is None
    with pytest.raises(SystemExit):
        parser.parse_args(["--collab-github", "--collab-materials"])


def test_github_lab_does_not_publish_a_management_listener_or_administrator():
    seed = {
        "actor_id": str(uuid4()),
        "admin_email": "offline@example.test",
        "admin_password": "unused",
    }
    info, targets = _lab_endpoints(_parser().parse_args(["--collab-github"]), seed)
    fields = {"token", "learning_key", "voice_source_key"}
    assert set(info) == {"actor_id", "base_url", "ws_url"} | fields
    assert len({info[k] for k in fields}) == 3
    assert info["base_url"] == "http://127.0.0.1:18184"
    assert info["ws_url"] == "ws://127.0.0.1:18184"
    assert targets == [(18184, {"actor_id": seed["actor_id"], **{k: info[k] for k in fields}})]
    old, prior = _lab_endpoints(_parser().parse_args(["--collab-materials"]), seed)
    assert old["control_url"] == "http://127.0.0.1:18185"
    assert prior[0] == (18185, {}) and len(prior) == 2
    assert len({old[k] for k in fields} | {info[k] for k in fields}) == 6


@pytest.mark.asyncio
async def test_github_signed_brief_uses_the_existing_synthetic_selector(monkeypatch):
    key = uuid4().hex
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", key)
    subject, conversation = uuid4(), uuid4()
    args = key, str(subject), str(conversation)
    assert _project_request(*args)["learning_context"]["facts"]["project"]["material"] == _BRIEF
    material = _BRIEFS["github"]
    body = CoachTurn.model_validate(_project_request(*args, material=material))
    assert body.input_text == PROJECT_REQUEST
    assert verify_learning(
        body.learning_context,
        subject_id=subject,
        conversation_id=conversation,
        client_token=body.client_token,
        problem_id=None,
    ) == {"project": {"material": material}}
    assert "\n" not in material
    for label in ("【S1】本人：", "【S2】团队：代码：", "【S3】团队：提交：", "【S4】团队：PR："):
        assert label in material
    task = selection_task(select_evidence(parse_material(material)))
    request = SimpleNamespace(messages=[SimpleNamespace(content=task)])
    events = [e async for e in TextProvider().stream_resolved(None, None, request)]
    assert events[0].message_delta == events[-1].response.content == "A"
    assert events[-1].response.provider == "fake"
    _check_github_opening(
        cited_probe(select_evidence(parse_material(material)), events[-1].response.content),
        cited=True,
    )


@pytest.mark.asyncio
async def test_github_advances_only_on_delivery_and_resets_after_review():
    grant = SimpleNamespace(
        access=SimpleNamespace(
            context=SimpleNamespace(workspace_id=str(uuid4()), user_id=str(uuid4())),
            subject_id=uuid4(),
            agent_id=uuid4(),
        ),
        conversation_id=uuid4(),
        thread_id=uuid4(),
        agent_version_id=uuid4(),
    )
    questions = LocalQuestions(scenario="github")
    brief = practice.Brief("后端开发", _BRIEFS["github"], "project")

    async def frames():
        yield bytes(3200)

    async def begin():
        panel, _ = questions.begin(grant)
        provider = PracticeProvider()
        transcript = await provider.recognize(frames(), Usage())
        return panel, transcript, provider.answer

    expected = ("开始面试。", "更正，我没参与缓存实现，我只负责复核监控告警。", "结束面试并复盘。")
    _, rounds = _SCENARIOS["github"]
    assert rounds == (1, 2, 2)
    try:
        for index, text in enumerate(expected):
            # A superseded attempt must not advance the transcript.
            _, cancelled, _ = await begin()
            panel, heard, draft = await begin()
            assert cancelled == heard == text
            turn = PracticeTurn(prior=panel.practice)
            turn.consent(brief)
            answer = turn.complete(heard, draft, practice.plan(turn.state, heard))
            assert "【" not in answer
            if index < 2:
                assert draft != answer and "缓存" not in draft and "告警" not in draft
            if index == 1:
                assert "告警" in answer and "缓存" not in answer and not turn.result.use_material
            questions.finish_practice(grant.thread_id, panel, turn.result)
            progress = practice.report(turn.result)
            assert progress["round"] == rounds[index]
            assert progress["finished"] is (index == 2)
        assert progress["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
        assert (await begin())[1] == expected[0]
    finally:
        questions.close()
