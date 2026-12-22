"""Build the bounded UI request in the same budgeted turn as the answer."""

import re

from apps.api.coach_input import CoachTurn
from packages.agent_templates.animation_tool import animation_menu
from packages.core.animation_catalog import ANIMATIONS
from packages.core.animation_methods import ANIMATION_METHODS

_TEXT_ONLY = re.compile(
    r"(?:不(?:要|想|用|需要|希望|必)?|无须|无需|别|禁止|请勿)(?:给我|任何|再|用|生成|显示|展示|加|出|带|配|看|画|做|放|发|打开){0,4}"
    r"(?:图|动画|演示|卡片|视图|表格|可视化|动图|交互|组件|ui)"
    r"|(?:只|纯|仅|限)(?:需|用|给|要|看|有|以|通过)?(?:文字|文本|纯文本|一句话|代码)"
    r"|(?:文字|文本)(?:即可|版|就好)|无图|不要画|别画|无需画|一句话"
    r"|(?:no|without)(?:any)?(?:ui|animation|diagram|visual)|(?:plain)?textonly"
    r"|\[\[(?:ui|view):|interactive_view|<script|(?:https?|javascript):",
    re.I,
)
_CATALOG = re.compile(r"动画|动图|演示|图解|可视化|播放|展示|看一遍|animate|visuali[sz]e", re.I)


def _animation(number: int) -> str:
    title = ANIMATIONS[number]
    method = ANIMATION_METHODS.get(number)
    return f"#{number} {title}" + (f"（动画实际采用{method}）" if method else "")


def _menu(text: str, problem: int | None) -> str:
    if problem is not None:
        return (
            "本题限定" + _animation(problem)
            if problem in ANIMATIONS
            else f"本题限定 #{problem}，无原题动画。"
        )
    # Avoid a full animation catalogue on an ordinary conversation turn.
    folded = "".join(text.split()).casefold()
    matches = [
        _animation(number)
        for number, name in ANIMATIONS.items()
        if "".join(name.split()).casefold() in folded
        or (number in {146, 460} and name[:3].casefold() in folded)
    ]
    if not matches and _CATALOG.search(text):
        return "可调用的原题动画（编号 题名）：" + animation_menu()
    return "匹配的原题动画：" + "、".join(matches) if matches else ""


def interactive_task(
    payload: CoachTurn, text: str, problem: int | None, lesson: str | None
) -> str | None:
    if _TEXT_ONLY.search("".join(text.split())):
        return None
    question = lesson or f"本轮问题：\n{payload.input_text}"
    menu = _menu(text, problem)
    return (
        f"{question}\n\n"
        "先判断用户意图。仅当用户请求直观演示或确实有助于理解时生成交互视图。"
        "普通聊天、拒绝配图、信息不足或不匹配时首行写 [[ui:none]]。"
        "其余情况首行严格写 [[ui:后接单行紧凑JSON再接]]，不用围栏或注解。"
        'JSON结构 {"v":1,"blocks":[一个组件对象]}，字段严格如下。\n'
        '已有题解优先调用 show_animation，组件 {"type":"animation","problem_id":题号整数}。'
        "只匹配确切的题目，不猜相似题，不写网址。提供动画采用的解法时，正文只按该解法讲。"
        f"{menu}\n"
        '用户要求自定义数据时优先原样传值。移零 {"type":"example","kind":"array","input":[0,2]}，'
        '二分查找 {"type":"example","kind":"binary_search","input":[1,4],"target":4}，'
        '无重复字符最长子串 {"type":"example","kind":"sliding_window","input":"aba"}。'
        "长度至多12，整数-999到999，移零非空，二分非降序，字符串仅中英文和数字。"
        "未指定数据且没有合适动画可用同样三种示例省略input和target。"
        "不得擅改用户数据或用默认例替代自定义要求。"
        "选择example时，讲解和演示必须采用相同操作和零基下标。"
        "移零按R顺扫，遇非零与W处互换后W加一，仅W<R时W处必是零，W=R原位不变。"
        "二分闭区间，中点向下取整，首次命中即返回，不讨论其他取整方式。"
        "滑窗先查看候选R和已有区间[L,R)，再更新L=max(L,旧位置+1)，加入后为[L,R+1)。"
        "引用原题动画时不要臆测播放器的预设输入、步骤或高亮，举例注明另举。"
        "\n首行后必须换行，从第二行起用中文完整作答，简明解释关键变化和依据。一般不超过六行，不加题外扩展。"
        "正文能独立阅读，遵守本轮提示层级，除非明确要求展开，不堆砌延伸变体和附加练习。"
        "不复述控制行、不假称已运行代码或已成功渲染。"
    )
