"""Compile a single explicit display request. Admission belongs to the caller."""

import re

from packages.core.interactive import normalize_view

_HEAD = re.compile(
    r"(?:请(?:帮我)? *)?(?:画出?|绘制|展示|显示|生成|制作|给出|用|使用|做成)? *"
    r"(?:一[张个条])? *(柱状图|柱图|条形图|步骤条|步骤序列|有向图|有向加权图|加权有向图)"
    r"(?= |[：:，,]|展示|显示|呈现|演示|起点) *(.*)"
)
_SEP = r" *[、,，;；] *"
_NAME = r"[a-zA-Z一-鿿][a-zA-Z0-9一-鿿]{0,31}"
# Free-form prose must not be swallowed as a title, label or first step.
_AMBIGUOUS = re.compile(
    r"不|别|勿|禁止|拒绝|无须|无需|取消|除了?|忽略|假设|如果|例如|引用|原话|他说|她说|用户说"
    r"|改为|换成|改成|替换|重新|调整|排序|升序|降序|逆序|倒序|反转|重排|按|从大|从小|依次|先"
    r"|计算|求|合计|总计|平均|均值|占比|比例|百分|差值|翻倍|累计|累加|转换|归一化|最大|最小"
    r"|加上|减去|乘以|除以|相加|相减|相乘|相除|增加|减少|去重|倒排|颠倒|交换|分别|每个"
    r"|再|另|并|同时|然后|接着|附上|以及|解释|说明|表格|动画|柱图|条形图|柱状图|步骤条|步骤序列"
    r"|请|帮我|给出|展示|显示|绘制|生成|画出|高亮|突出|选中|焦点|仅|只要|只用|去掉|剔除|过滤"
    r"|(?:sort|reverse|average|sum|ignore|without|instead|not|then)",
    re.IGNORECASE,
)
_PAIR = re.compile(
    rf"(?:(?P<key>{_NAME})(?: *[=:：＝] *| *为 *| +)|(?P<bare>[a-zA-Z一-鿿]{{1,32}}))"
    r"(?P<number>[-−]?(?:0|[1-9][0-9]{0,5}))"
)
_EDGE = re.compile(rf"({_NAME}) *(?:→|->) *({_NAME}?) *(?:权重(?:为)?|权为|[=:：]) *([0-9]{{1,3}})")


def _name(value: str) -> bool:
    return bool(re.fullmatch(_NAME, value) and not _AMBIGUOUS.search(value))


_COLUMN_DISPLAY = re.compile(
    r"(?:请(?:帮我)? *)?(?:用|使用|画出?|绘制|展示|显示|生成|制作|给出|做成|制成|整理成|画成)? *"
    r"(?:一[个张幅])? *(?:(?:可?交互式?|可点击)的?)? *"
    r"(表格|对照表|对比表|柱形图|柱状图|条形图|柱图)(?:展示|显示|呈现|列出)?"
)
_ASSIGN = r" *(?:分别|依次)? *(?:是|为)? *[:：=]? *"
_COLUMNS = re.compile(
    rf"(?P<key>标签|行标题|行名|名称|类别|项目名|项目){_ASSIGN}"
    r"(?P<labels>[^。；;:：=]+?) *(?:[，,；;。]|和|与) *"
    rf"(?:对应的?)?(?P<value>数值|值|数量){_ASSIGN}(?P<values>[^。；;:：=]+)"
)
_FOCUS = re.compile(rf"(?:并|请)?(?:高亮|选中|突出)(?:标签)? *[:：]? *({_NAME})")
_EXTREME = (
    r"(?:哪一?(?:个|项|行|组)?(?:标签|项目|类别)?(?:的?(?:数值|值|数量))?最[大小高低]"
    r"|最[大小高低](?:值|的)?(?:是)?哪一?[个项行组])"
)
_COMMENT = re.compile(
    r"(?:并|再|并且|同时)?(?:请)?(?:正文)?(?:用一句话|一句话|附一句|简短|简要)?"
    r"(?:(?:说明|解释|简述|总结)(?:一下|数据特点|结果|要点|趋势)?"
    rf"|(?:说明|指出|告诉我|说说|回答|解释|请问)?{_EXTREME})[？?]?"
)
_COLUMN_RESERVED = re.compile(
    r"标签|数值|对应|条件|若|否则|原文|示例|举例|假如|有序|排序|单位|主题|标题|题目|"
    r"换算|翻番|加倍|总和|之和|差额|乘积|中位|平方|正序|从高|从低|最[高低]|"
    r"绘图|图表|柱形图|曲线|折线|饼图|步骤|高亮|选中|命令|指令|输出|改用|改为|"
    r"无图|只|纯文本|或者|一句话|假定|仅当|必须|表述|提到|改写|图解|有向图|代码|"
    r"^(?:if|else|chart|table|total|no|unless|except|without|minus|plus)$",
    re.I,
)
_ZH_DIGITS = "零一二三四五六七八九"
_ZH_PLACE = re.compile(r"(零?)([一二三四五六七八九])([十百千]?)")


def _integer(token: str) -> int | None:
    """Accept exact integers only. Do not guess a missing place in e.g. 一百二."""
    sign = -1 if token.startswith(("-", "−", "负")) else 1
    digits = token[1:] if sign < 0 else token
    if re.fullmatch(r"0|[1-9][0-9]{0,5}", digits):
        return sign * int(digits)
    if digits in ("零", "〇"):
        return 0
    if not re.fullmatch(r"[零一二三四五六七八九十百千两]{1,8}", digits):
        return None
    if digits != "两" and re.search(r"两(?!百|千)", digits):
        return None
    if digits.startswith("十"):
        digits = "一" + digits
    digits = digits.replace("两", "二")
    value = previous = pos = 0
    while pos < len(digits):
        part = _ZH_PLACE.match(digits, pos)
        if not part:
            return None
        place = {"": 1, "十": 10, "百": 100, "千": 1000}[part[3]]
        if (previous and previous <= place) or bool(part[1]) != (previous > place * 10):
            return None
        value += _ZH_DIGITS.index(part[2]) * place
        previous, pos = place, part.end()
    return sign * value


def _items(text: str) -> list[str]:
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return re.split(_SEP, text)


def _column_block(command: str) -> dict | None:
    """Consume one display verb, two named lists and only closed, non-transforming tails."""
    if not re.search(r"表格|对[照比]表|柱[形状]?图|条形图", command):
        return None
    # Keep clause boundaries intact. A full stop inside a list is not a comma.
    parts = re.split(r" *([，,；;。]) *", re.sub(" +", " ", command))
    focus = None
    if len(parts) > 1 and _COMMENT.fullmatch(parts[-1]):
        del parts[-2:]
    if len(parts) > 1 and (selected := _FOCUS.fullmatch(parts[-1])):
        focus = selected[1]
        del parts[-2:]
    text = "".join(parts)
    display = _COLUMN_DISPLAY.match(text)
    if display:
        text = re.sub(r"^ *[：:，,。]? *", "", text[display.end() :])
    elif wrapped := re.fullmatch(
        r"(?:请)?(?:把|将) *(.+?)(?:的?数据)? *((?:做成|制成|整理成|画成).+)", text
    ):
        display = _COLUMN_DISPLAY.fullmatch(wrapped[2])
        if not display:
            return None
        text = wrapped[1]
    else:
        # Data first. Do not search past unrelated prose for a display instruction.
        if not (display := _COLUMN_DISPLAY.fullmatch(parts[-1])):
            return None
        text = "".join(parts[:-2])
    columns = _COLUMNS.fullmatch(text)
    if not columns:
        return None
    labels = _items(columns["labels"])
    numbers = columns["values"]
    # An unbracketed thousands separator is indistinguishable from a list comma.
    if not numbers.startswith("[") and re.search(r"[0-9],[0-9]{3}(?![0-9])", numbers):
        return None
    raw = _items(numbers)
    if (
        not 2 <= len(labels) <= 10
        or len(set(labels)) != len(labels)
        or len(labels) != len(raw)
        or any(not _name(s) or _COLUMN_RESERVED.search(s) for s in labels)
    ):
        return None
    if focus is not None:
        if ordinal := re.fullmatch(r"第(.+)[项行]", focus):
            index = _integer(ordinal[1])
            if focus in labels or index is None or not 1 <= index <= len(labels):
                return None
        elif focus not in labels:
            return None
    values = []
    for token in raw:
        number = _integer(token)
        if number is None:
            return None
        values.append(number)
    title = display[1]
    if title.endswith("表") or title == "表格":
        return {
            "type": "table",
            "title": title,
            "columns": [columns["key"], columns["value"]],
            "rows": [[k, n] for k, n in zip(labels, values, strict=True)],
        }
    return {"type": "bars", "title": title, "labels": labels, "values": values}


def _bars(body: str, title: str) -> dict | None:
    labels, values = [], []
    for item in re.split(_SEP, body):
        match = _PAIR.fullmatch(item)
        if not match:
            return None
        label = match["key"] or match["bare"]
        if not _name(label) or label.endswith(("为", "是", "等于")):
            return None
        labels.append(label)
        values.append(int(match["number"].replace("−", "-")))
    return {"type": "bars", "title": title, "labels": labels, "values": values}


def _sequence(body: str, title: str) -> dict | None:
    parts = re.split(_SEP, body)
    focus = re.fullmatch(r"(?:高亮|选中|突出|焦点为) *[:：]? *(.+)", parts[-1])
    if not focus:
        return None
    items = [s for part in parts[:-1] for s in re.split(r" *(?:→|->) *", part)]
    if len(items) < 2 or not all(map(_name, items)) or items.count(focus[1]) != 1:
        return None
    return {"type": "sequence", "title": title, "items": items, "active": items.index(focus[1])}


def _graph(body: str, title: str) -> dict | None:
    parts = re.split(_SEP, body)
    start = re.fullmatch(rf"起点 *(?:为|[=:：])? *({_NAME})", parts[0])
    if not start:
        return None
    nodes: dict[str, int] = {}
    edges = []
    for item in parts[1:]:
        edge = _EDGE.fullmatch(item)
        if not edge or not _name(edge[1]) or not _name(edge[2]):
            return None
        src = nodes.setdefault(edge[1], len(nodes))
        dst = nodes.setdefault(edge[2], len(nodes))
        edges.append([src, dst, int(edge[3])])
    if start[1] not in nodes:
        return None
    return {
        "type": "graph",
        "title": title,
        "nodes": list(nodes),
        "edges": edges,
        "start": nodes[start[1]],
    }


def literal_view(text: str) -> dict | None:
    """Accept one complete, bounded, single-line command or defer the entire turn."""
    if not isinstance(text, str) or len(text) > 1024 or not text.isprintable():
        return None
    command = text.strip(" ").removesuffix("。").rstrip(" ")
    if block := _column_block(command):
        return normalize_view({"v": 1, "blocks": [block]})
    head = _HEAD.fullmatch(command)
    if not head:
        return None
    kind, body = head.groups()
    title = kind
    data = re.sub(r"^(?:展示|显示|呈现|演示)? *[：:，,]? *", "", body)
    if kind in ("柱状图", "柱图", "条形图"):
        # A failed pair of columns must not be reinterpreted as compact pairs
        # merely because the supplied labels happen to end in digits.
        if _COLUMNS.fullmatch(re.sub(" +", " ", data)):
            return None
        block = _bars(data, title)
        # A comma before a value-less key cannot distinguish a title from a
        # missing observation. Require a colon and multiple complete pairs.
        if block is None:
            named = re.fullmatch(r"(?:展示|显示|呈现)([a-zA-Z一-鿿]{1,16}) *[：:] *(.+)", body)
            if named and _name(named[1]) and re.search(_SEP, named[2]):
                block = _bars(named[2], named[1])
    elif kind in ("步骤条", "步骤序列"):
        block = _sequence(data, title)
    else:
        block = _graph(data, title)
    return normalize_view({"v": 1, "blocks": [block]}) if block else None
