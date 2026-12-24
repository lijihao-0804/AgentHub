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
    head = _HEAD.fullmatch(text.strip(" ").removesuffix("。").rstrip(" "))
    if not head:
        return None
    kind, body = head.groups()
    title = kind
    data = re.sub(r"^(?:展示|显示|呈现|演示)? *[：:，,]? *", "", body)
    if kind in ("柱状图", "柱图", "条形图"):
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
