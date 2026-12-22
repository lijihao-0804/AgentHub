"""Build the bounded UI request in the same budgeted turn as the answer."""

import re

from apps.api.coach_input import CoachTurn
from packages.agent_templates.interactive import rendering_task

_TEXT_ONLY = re.compile(
    r"(?:不(?:要|想|用|需要|希望|必)?|无须|无需|别|禁止|请勿)(?:给我|任何|再|用|生成|显示|展示|加|出|带|配|看|画|做|放|发|打开){0,4}"
    r"(?:图|动画|演示|卡片|视图|表格|可视化|动图|交互|组件|ui)"
    r"|(?:只|纯|仅|限)(?:需|用|给|要|看|有|以|通过)?(?:文字|文本|纯文本|一句话|代码)"
    r"|(?:文字|文本)(?:即可|版|就好)|无图|不要画|别画|无需画|一句话"
    r"|(?:no|without)(?:any)?(?:ui|animation|diagram|visual)|(?:plain)?textonly"
    r"|\[\[(?:ui|view):|interactive_view|<script|(?:https?|javascript):",
    re.I,
)


def interactive_task(
    payload: CoachTurn, text: str, problem: int | None, lesson: str | None
) -> str | None:
    if _TEXT_ONLY.search("".join(text.split())):
        return None
    question = lesson or f"本轮问题：\n{payload.input_text}"
    return rendering_task(question, text, problem)
