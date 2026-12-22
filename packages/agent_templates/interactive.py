"""Model instructions for the opt-in, declarative coaching renderer."""

import re

from packages.agent_templates.animation_tool import animation_menu
from packages.core.animation_catalog import ANIMATIONS
from packages.core.animation_methods import ANIMATION_METHODS

_CATALOG = re.compile(r"动画|动图|演示|图解|可视化|播放|展示|看一遍|animate|visuali[sz]e", re.I)


# A request for a chart or a custom array needs the component vocabulary,
# not the full list of player IDs. Explicit problem numbers/titles win above it.
_DATA_REQUEST = re.compile(r"表格|柱(?:状|形)?图|折线|步骤(?:条|序列)|流程|工作流|\[\s*[-+]?\d")


_COMPOSITION = (
    "还可按用户数据和意图直接创作组件，适用算法外的流程、对比与教学。"
    "可组合不同组件或同一类型的不同实例，按用户指定的顺序、数值、单位和名称排列。"
    "只提供用户所需的数据，不能照抄格式示范或杜撰事实。"
    '表格 {"type":"table","title":"成本","columns":["项目","元"],"rows":[["材料",3],["运输",5]]}，'
    "1到5列，1到8行，行宽等于列数，单元格为文本或整数。"
    '柱图 {"type":"bars","title":"增减","labels":["东","西"],"values":[-2,4]}，'
    "一一对应1到10项，values为整数。"
    '步骤条 {"type":"sequence","title":"阶段","items":["准备","复核"],"active":1}，'
    "1到12个文本，active为当前项下标，第一个为0。"
    "表格、柱图、步骤条都要title，至多48字，单元格最多64字，其他文本最多32字。"
    "列名或标签不重复。文本非空、单行、首尾无空格，无链接、尖括号、反引号或控制串。"
    "整数绝对值至多999999。\n"
)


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
    if not matches and _CATALOG.search(text) and not _DATA_REQUEST.search(text):
        return "可调用的原题动画（编号 题名）：" + animation_menu()
    return "匹配的原题动画：" + "、".join(matches) if matches else ""


def rendering_task(question: str, text: str, problem: int | None) -> str:
    """The command is budgeted as part of this turn, never a persistent chat message."""
    menu = _menu(text, problem)
    return (
        f"{question}\n\n"
        "先判断用户意图。仅当用户请求直观演示或确实有助于理解时生成交互视图。"
        "普通聊天、拒绝配图、信息不足或不匹配时首行写 [[ui:none]]。"
        "其他情况用一行紧凑JSON，格式须严格满足，不用围栏或注解。"
        '[[ui:{"v":1,"blocks":[组件对象]}]]。blocks含1到4个对象，animation和example合计最多一块。\n'
        '已有题解优先调用 show_animation，组件 {"type":"animation","problem_id":题号整数}。'
        "只匹配确切的题目，不猜相似题，不写网址。提供动画采用的解法时，正文只按该解法讲。"
        f"{menu}\n{_COMPOSITION}"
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
        "假设用户无法看到任何组件，正文必须独立包含所问数据、关键步骤或操作结果。小表格用文字复述各行。遵守本轮提示层级，除非明确要求展开，不堆砌延伸变体和附加练习。"
        "从学习者的视角说清要点，不提协议、组件字段名、内部下标或页面位置。不要声称视图已显示、代码已运行。除非另有要求，条目按第几项描述，程序下标仍从0算。"
    )
