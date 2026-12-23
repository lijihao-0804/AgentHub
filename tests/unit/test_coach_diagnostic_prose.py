"""Task constraints should not become evidence or a request to think harder."""

import pytest

from apps.api.coach_presentation import _ACCURACY
from packages.model_gateway.effort import _question
from tests.unit.test_coach_v1_material import route as route

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("presentation", ["teaching-v1", "interactive-v1"])
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("他进门后，只说一句话就走了。帮我写两段回信，先感谢，再约时间。", "保留原意"),
        ("今天面试没过，我有点难受，想找人聊聊，不要给建议。", "自然回应"),
        (
            "帮我写一封邀请函，说明为什么选周六，再给两个备选时间，不确定的用括号标明。",
            "保留全部限制",
        ),
    ],
)
async def test_deliverable_controls_style(route, text, intent, presentation):
    await route.send(input_text=text, presentation=presentation)
    fields = route.submit.await_args.kwargs
    task = fields["model_task"]
    assert intent in task and "仅用一句话回答本轮问题" not in task
    assert _ACCURACY not in task and not fields["presentation_choices"]


@pytest.mark.parametrize(
    "text",
    [
        "面试时，我参与了项目的数据接入，团队把耗时降了一半。怎样说明个人贡献？",
        "团队提速两成，同事做了部署，我写了一个实验方案。怎样汇报我的成果？",
    ],
)
async def test_collaboration_does_not_assign_ownership_to_learner(route, text):
    await route.send(input_text=text, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert text in task and "本人动作" in task and "团队结果" in task and "勿补造" in task


@pytest.mark.parametrize(
    "text",
    [
        "请分析重试是否一定成功？",
        "为什么连接一直没有响应？详细说明原因。",
        "用户报告通知有延迟。如何判断是排队还是发送导致的？",
        "请解释 DNS TTL 对缓存的影响。",
        "最多二十个字，为什么雪是白色的？",
    ],
)
async def test_generated_checks_never_enter_gateway_effort_classification(route, text):
    await route.send(input_text=text, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert task and _question(task) == _question(text)


@pytest.mark.parametrize(
    "text",
    [
        "调研有300人参加，240人有回复，其中170人同意。请在50字内说明全体同意率。",
        "100件中20件还没测，80件里68件合格。最终合格率能确定吗？",
    ],
)
async def test_population_is_not_the_subset_observed_so_far(route, text):
    await route.send(input_text=text, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert "分母" in task and "可达上下界" in task
    if "字内" in text:
        assert "限长优先" in task


async def test_designing_a_diagnostic_is_not_the_same_as_proving_delivery(route):
    text = "设备一直在间歇抖动，目前没有采样记录，如何区分几种可能的原因？"
    await route.send(input_text=text, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert "单改变量" in task and "排除判据" in task and "记录者" not in task
