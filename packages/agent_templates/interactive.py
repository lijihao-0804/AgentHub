"""Model instructions for the opt-in, declarative coaching renderer."""

import json
import re

from packages.agent_templates.animation_tool import animation_menu
from packages.core.animation_catalog import ANIMATIONS, show_animation
from packages.core.animation_methods import ANIMATION_METHODS
from packages.core.interactive_intent import (
    custom_requested,
    intended_problem,
    requested_data_component,
)

_CATALOG = re.compile(r"动画|动图|演示|图解|可视化|播放|展示|看一遍|animate|visuali[sz]e", re.I)


# A request for a chart or a custom array needs the component vocabulary,
# not the full list of player IDs. Explicit problem numbers/titles win above it.
_DATA_REQUEST = re.compile(r"表格|柱(?:状|形)?图|折线|步骤(?:条|序列)|流程|工作流|\[\s*[-+]?\d")


_COMPOSITION = (
    "还可按用户数据和意图直接创作组件，适用算法外的流程、对比与教学。"
    "可组合不同组件或同一类型的不同实例，按用户指定的顺序、数值、单位和名称排列。"
    "只提供用户所需的数据，不能照抄格式示范或杜撰事实。混排时每块只解释用户要求的内容。"
    '表格 {"type":"table","title":"成本","columns":["项目","元"],"rows":[["材料",3],["运输",5]]}，'
    "1到5列，1到8行，行宽等于列数，单元格为文本或整数。"
    '小数、比例、百分数、带单位的结果用字符串，例如"2.5"、"3/4"、"75%"，不要写浮点数。'
    '柱图 {"type":"bars","title":"增减","labels":["东","西"],"values":[-2,4]}，'
    "一一对应1到10项，values为整数。"
    '步骤条 {"type":"sequence","title":"阶段","items":["准备","复核"],"active":1}，'
    "1到12个文本，active为当前项下标，第一个为0。"
    "表格、柱图、步骤条都要title，至多48字，单元格最多64字，其他文本最多32字。"
    "列名或标签不重复。文本非空、单行、首尾无空格，无链接、尖括号、反引号或控制串。"
    "整数绝对值至多999999。\n"
)


_SIMULATION = (
    "目录外或用户指定新输入时，可按要求直接设计动态过程。"
    '带非负权有向图的单源最短路优先用 {"type":"graph","title":"最短路",'
    '"nodes":["甲","乙","丙"],"edges":[[0,1,5],[1,2,2]],"start":0}。'
    "按用户给定顺序保留节点与边。节点名唯一，2到8个，每个最多12字。"
    "一到16条边，每条为源下标、目的下标、权重整数0到999。禁止自环、重复边。"
    "起点start与所有下标从0起。此模式仅提交输入，由平台计算Dijkstra过程，严禁提供steps。"
    "每轮从尚未定型且可达的点里选距离最小者，等距先定型下标小者，只有严格更短才更新前驱。"
    "正文按定型顺序核对：每个可达点只处理一次，用该点的距离更新出边时它已定型，后面不能再处理它。"
    "不可达点不定型。若只问结果，写所问的距离、路径或可达性即可。\n"
    '需展示其他新算法的连续变化时，逐帧生成 {"type":"trace","title":"交换",'
    '"frames":[{"caption":"初态","cells":[2,1],"active":0},'
    '{"caption":"交换后","cells":[1,2],"active":1}]}。'
    "生成2到12帧，每帧caption用简短自然语言，建议二十字内。不要写代码或比较符号，小于和大于用汉字，不能写尖括号。cells按顺序放1到12个整数或短文本，"
    "每项最多24字。active填当前帧应突出显示的格子下标，从0起且不能越界。"
    "从用户原始输入开始，严格按指定操作、时点和帧数推演。未指定时短例优先3到6帧。"
    "每步以上一帧为起点。若要求操作后展示完整数组，cells必须是更新后的整个数组，保留未处理部分，"
    "不能用不变的初始数组加文字说明代替变化。移动时同步更新沿途所有格子，按移动后的位置高亮。"
    "区分原始遍历次序和当前下标。逐帧对照相邻状态、说明和高亮，末帧须与正文结论一致。"
    "推演没有运行代码，不能称为实测。若数据过长则解释限制，不得默默缩减或换成无关示例。\n"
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
    if problem is None:
        problem = intended_problem(text)
    # Give the provider a complete, well-formed envelope without suggesting an
    # unrelated player (especially on a short "show the animation" follow-up).
    sample = show_animation(problem) if problem is not None else None
    if custom_requested(text):
        sample = None
        menu = "这轮有指定输入或做法，禁止固定动画和预设。动态参数组件无法表示时用trace或graph。"
        if problem is not None:
            menu += f"目标 #{problem} {ANIMATIONS.get(problem, '')}。"
    else:
        menu = _menu(text, problem)
    focus = requested_data_component(text) if problem is None else None
    if focus == "table":
        sample = {
            "type": "table",
            "title": "测量",
            "columns": ["批次", "均值"],
            "rows": [["甲", "2.5"]],
        }
    elif focus == "bars":
        sample = {"type": "bars", "title": "增减", "labels": ["甲", "乙"], "values": [2, -3]}
    direction = (
        f"本轮指定了{focus}。若数据充分且符合限制，首行必须包含这个类型的组件，"
        "不能用正文、Markdown 或其他示例代替。行点击、选中切换由界面提供，"
        "不添加事件、样式等字段。先复核派生值、单位、先后与高亮位置，确保和正文一致。"
        "只借用示例结构，按本轮实际数据重写全部内容。\n"
        if focus
        else ""
    )
    example = sample or {
        "type": "sequence",
        "title": "阶段",
        "items": ["准备", "检查"],
        "active": 0,
    }
    header = json.dumps({"v": 1, "blocks": [example]}, ensure_ascii=False, separators=(",", ":"))

    return (
        f"{question}\n\n"
        "先判断用户意图。仅当用户请求直观演示或确实有助于理解时生成交互视图。"
        "普通聊天、拒绝配图、信息不足或不匹配时首行写 [[ui:none]]。"
        "其他情况用一行紧凑JSON，格式须严格满足，不用围栏或注解。"
        f"{direction}完整首行示例 [[ui:{header}]]\n"
        "只替换blocks数组内的对象。检查JSON闭合后还要写两个右方括号，立即换行写正文。"
        "blocks含1到4个对象，animation、example、graph、trace四类合计最多一块。\n"
        "已有题解优先调用 show_animation，使用animation并将problem_id填为该题的整数编号。"
        "用户明确要求演示时直接用可交互组件，追问沿用本会话最近明确指定的题目。"
        "若题意不明确先澄清。不要用文字画假播放器、输出网页源码或让学习者保存文件打开。"
        "已有题目若明确要求不同输入或算法，优先用自定义演示，不给固定原题动画。只匹配确切的题目，不猜相似题，不写网址。提供动画采用的解法时，正文只按该解法讲。"
        f"{menu}\n{_COMPOSITION}{_SIMULATION}"
        "用户给出数据时，以下三种标准算法优先选可编辑的example，原样传值。"
        "只有指定其他做法或需要不同展示时才改用trace。"
        '移零 {"type":"example","kind":"array","input":[0,2]}，'
        '二分查找 {"type":"example","kind":"binary_search","input":[1,4],"target":4}，'
        '无重复字符最长子串 {"type":"example","kind":"sliding_window","input":"aba"}。'
        "长度至多12，整数-999到999，移零非空，二分非降序，字符串仅中英文和数字。"
        "未指定数据且没有合适动画可用同样三种示例省略input和target。"
        "不得擅改用户数据或用默认例替代自定义要求。"
        "选择example时，讲解和演示必须采用相同操作和零基下标。"
        "移零按R顺扫，遇非零与W处互换后W加一，仅W<R时W处必是零，W=R原位不变。"
        "二分闭区间，中点向下取整，首次命中即返回，不讨论其他取整方式。"
        "滑窗先查看候选R和已有区间[L,R)，再更新L=max(L,旧位置+1)，加入后为[L,R+1)。"
        "引用原题动画时不要臆测播放器的预设输入、步骤或高亮。未要求举例时不要另编案例。"
        "\n首行后必须换行，从第二行起用中文完整作答。先答核心问题，解释机制和依据。按要求展开步骤、取舍和例子，明确限长时优先遵守。不加题外扩展。"
        "假设用户无法看到任何组件，正文必须独立包含所问数据、关键步骤或操作结果。小表格用文字复述各行。遵守本轮提示层级，除非明确要求展开，不堆砌延伸变体和附加练习。"
        "从学习者的视角说清要点，不提协议、组件字段名、内部下标或页面位置。不要声称视图已显示、代码已运行。除非另有要求，条目按第几项描述，程序下标仍从0算。"
    )
