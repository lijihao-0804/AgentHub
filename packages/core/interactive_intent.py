"""Conservative checks on the current question, independent of prior selections."""

import re
import unicodedata

from packages.core.animation_catalog import ANIMATIONS
from packages.core.presentation import PROBLEM_BY_KIND

_DATA_COMPONENT = re.compile(
    r"(?P<sequence>步骤序列|步骤条|步骤导航|阶段切换器)"
    r"|(?P<table>表格|对照表|对比表)|(?P<bars>柱状图|条形图|柱图)"
)
_REQUEST_COMPONENT = re.compile(
    r"(?:输出|给出|提供|生成|展示|制作|做成?|整理成|画出?|创建|绘制|列出|附上|使用|请用|用一|改用)"
    r"[^,。;!?：:]{0,22}$"
)
_VETO_COMPONENT = re.compile(
    r"(?:不要|不用|不必|别|无需|不需要|禁止|拒绝|取消|不想|请勿)[^,。;!?]{0,26}$"
)


def requested_data_component(text: str) -> str | None:
    """Hint at a single explicitly requested format, never grant a view or infer data."""
    if len(text) > 2400 or "```" in text:
        return None
    compact = "".join(unicodedata.normalize("NFKC", text).split())
    compact = re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"|《[^》]*》|『[^』]*』|`[^`]*`', "…", compact)
    if re.search(r"私人|个人材料|我的(?:笔记|学情|进度|记录)|仅文字|纯文本|仅用文字", compact):
        return None
    kinds = set()
    for match in _DATA_COMPONENT.finditer(compact):
        prefix = compact[max(0, match.start() - 36) : match.start()]
        if _VETO_COMPONENT.search(prefix):
            return None
        if re.search(r"(?:如何|怎样|怎么|为什么|为何)[^,。;!?]{0,18}$", prefix) or re.match(
            r"(?:的)?(?:定义|概念|含义|原理|区别|源码|代码|实现方式)", compact[match.end() :]
        ):
            continue
        if _REQUEST_COMPONENT.search(prefix):
            kinds.add(match.lastgroup)
    return kinds.pop() if len(kinds) == 1 else None


_NUMBERED = re.compile(
    r"(?:#|力扣|题号|(?<![a-z])(?:lc|leetcode|problem|exercise))\s*[:#]?\s*\d"
    r"|(?:第\s*|(?<!\d))\d+\s*(?:道|号)?题",
    re.I,
)
_NAMES = {"".join(name.split()).casefold(): pid for pid, name in ANIMATIONS.items()}
_NAMES.update(lru=146, lfu=460, 二分查找=704, 移零=283)
_SWITCH = re.compile(r"切换到|切换成|换成|换到|换用|改成|改为|改用|切到")
# Longest first so e.g. 最短单词距离 III does not also select I and II.
_TITLE = re.compile("|".join(map(re.escape, sorted(_NAMES, key=len, reverse=True))))
_BEFORE = re.compile(
    r"(?:^|[^\w]|演示|展示|播放|打开|讲解|解释|看看|看|讲讲|讲|用|学|问|换成|换到|改成|改为|"
    r"切到|切换到|关于|一下|这个|那个|题目|动画|和|与|或|对比|比较|把|将|图解|可视化|模拟)$"
)
_AFTER = re.compile(
    r"(?:$|[^\w]|的|题目|这题|这道题|原题|动画|演示|图解|怎么|如何|为什么|为何|是什么|"
    r"算法|做法|过程|思路|代码|解法|中|里|吧|吗|呢|用|换成|改用|改成|改为|在|目标|[+-]?[0-9])"
)
_ALIAS = re.compile(r"(?<![a-z0-9_])(?:lru|lfu)(?![a-z0-9_])", re.I)
_TIE_BREAK = re.compile(r"(?:同频|频次相同|频率相同).{0,12}?(?:按|用|采用)\s*lru", re.I)


def intended_problem(text: str) -> int | None:
    """Infer a single named exercise only. Explicit IDs belong to the route."""
    text = unicodedata.normalize("NFKC", text)
    if _NUMBERED.search(text):
        return None
    # A named destination supersedes the source, but a data edit retains it.
    destination = _SWITCH.split(text)[-1]
    if destination != text and (pid := _named_problem(destination)):
        return pid
    return _named_problem(text)


def _named_problem(text: str) -> int | None:
    ids = {_NAMES[m[0].casefold()] for m in _ALIAS.finditer(text)}
    folded = "".join(text.split()).casefold()
    for match in _TITLE.finditer(folded):
        prefix = folded[max(0, match.start() - 6) : match.start()]
        if _BEFORE.search(prefix) and _AFTER.match(folded, match.end()):
            ids.add(_NAMES[match[0]])
        elif match[0] not in ("lru", "lfu"):
            # A second, unbounded title fragment makes the request ambiguous.
            return None
    return next(iter(ids)) if len(ids) == 1 else None


_ARRAY = re.compile(r"\[\s*([+-]?[0-9]+(?:\s*[,、]\s*[+-]?[0-9]+)*)?\s*\]")
_RANGE = re.compile(r"(?:区间|范围|窗口|下标|索引|边界)\s*(?:是|为|在|变成|:)?\s*$")
_TARGET = re.compile(
    r"(?:目标值?|(?<![a-z0-9_.])target|查找|寻找|找|搜索)\s*"
    r"(?:从\s*[+-]?[0-9]+\s*)?(?:改为|改成|换成|为|是|=|:)?\s*"
    r"([+-]?[0-9]+)(?![a-z0-9_]|\.[0-9]|\s*(?:(?:道|号)?题|次|步|轮|遍|个))",
    re.I,
)
_STRING = re.compile(
    r"""["'「“]([A-Za-z0-9\u4e00-\u9fff]{0,80})["'」”]"""
    r"|(?:(?:字符串|输入串|字串|输入)\s*(?:改为|改成|换成|为|是|=|:)|(?<![a-zA-Z0-9_.])s\s*[=:])\s*"
    r"([A-Za-z0-9\u4e00-\u9fff]{1,80}?)(?=$|[^\w]|演示|进行|计算|求解|模拟)"
    r"|(?:用|按|拿|输入|换成|改成|改为|字符串)\s*(?:字符串\s*)?"
    r"([A-Za-z0-9\u4e00-\u9fff]{1,80}?)(?=\s*(?:来|进行|动态|逐步)?(?:演示|模拟|跑一遍|做例子))"
    r"|(?:换成|改为|改成)\s*([A-Za-z0-9\u4e00-\u9fff]{1,80})(?=$|[^\w])"
    r"|(?:用|按|拿|输入|字符串|滑窗|滑动窗口|最长子串)\s*"
    r"([A-Za-z0-9]{1,80})(?![A-Za-z0-9_]|\s*[=:])"
)
_WINDOW = re.compile(
    r"滑窗|滑动窗口|无重复字符|最长子串|字符串|(?:#|lc|力扣)\s*0*3(?!\d)|第\s*0*3\s*题"
    r"|(?<![a-z0-9_.])s\s*[=:]",
    re.I,
)
_STRING_TITLES = re.compile(
    "|".join(re.escape(t) for t in ANIMATIONS.values() if _WINDOW.search(t) and t != ANIMATIONS[3])
)
_REJECT_PRESET = re.compile(
    r"(?:别|不(?:用|要|想|需要|必)|无需|请勿|禁止)\s*(?:再|给我|用|看|播放|使用|展示|放|套用)*"
    r"\s*(?:原题|预设|默认|固定|内置)"
)
_METHOD = re.compile(
    r"堆排|(?:换|改|用)(?:另一|另|不同的)种?(?:算法|解法|方法|做法|思路)"
    r"|(?:换|改)一种(?:算法|解法|方法|做法|思路)"
    r"|(?:采用|使用|请用|要求用|指定|换用|用|换成|改为|改成|换到|切到)\s*(?:一个)?"
    r"(?:大顶堆|小顶堆|最大堆|最小堆|优先队列|桶排序|归并排序|插入排序|快速排序|冒泡排序|"
    r"覆盖(?:法|写入)?|先覆盖|左闭右开|开区间|向上取整|线性查找|顺序查找)"
)
_CUSTOM = re.compile(
    r"自定义|自选数据|(?:不同|自己|我给|我提供|我指定|新|另一组|另外一组|另外|其他|这组|下面)"
    r"的?(?:数据|例子|输入|样例|数组|参数|用例|序列|字符串)"
    r"|(?:换|改)(?:一|另|另一)?(?:组|个|套)(?:数据|输入|样例|参数|例子)"
    r"|第\s*[0-9]+\s*(?:大|小)"
    r"|(?<![a-z0-9_.])(?:n|k)\s*(?:=|为|是|改成|改为|取|:)\s*[+-]?[0-9]+"
    r"|(?:用|按|换|拿|试|输入|改|看|数组|初始值|序列|字符串).{0,16}[「“][^\n」”]{0,150}[」”]"
    r"|(?:用|按|拿|试|输入|数组|初始值|序列|字符串)\s*\[[^\]\n]{0,150}\]"
    r"|(?:容量|上限|大小|参数|(?<![a-z0-9_.])capacity)\s*(?:为|=|是|成|改成|改为|:)?\s*"
    r"(?:\d+|[零一二三四五六七八九十两]+(?![样致]))"
    r"|(?:设|取|用)\s*(?:为|=|是|成|改成|改为)?\s*\d+\s*(?:的|来|演示|$)"
    r"|(?:压入|入栈|推入|插入|依次访问|依次放入|push\s*\()\s*[+-]?\d+",
    re.I,
)
_BARE_ARRAY = re.compile(
    r"(?:数组|序列|输入|用|拿|换成|改成|改为|(?<![a-z0-9_.])nums)\s*(?:为|是|=|:)?\s*"
    r"([+-]?[0-9]+(?:\s*[,、]\s*[+-]?[0-9]+)+)(?![0-9]|\.[0-9])",
    re.I,
)


def _arrays(text: str) -> set[tuple[str, ...]]:
    arrays = set()
    for match in sorted(
        [*_ARRAY.finditer(text), *_BARE_ARRAY.finditer(text)], key=lambda m: m.start()
    ):
        prefix = text[max(0, match.start() - 16) : match.start()]
        if _RANGE.search(prefix):
            continue
        if re.search(r"(?:换成|改成|改为)\s*$", prefix) or match[0].startswith(
            ("换成", "改成", "改为")
        ):
            arrays.clear()
        arrays.add(tuple(re.findall(r"[+-]?[0-9]+", match[1] or "")))
    return arrays


def _strings(text: str) -> set[str]:
    if not _WINDOW.search(text):
        # A standalone substitution need not repeat the current exercise name.
        quoted = re.findall(
            r"""(?:用|拿|输入|换成)\s*["'「“]([A-Za-z0-9\u4e00-\u9fff]{0,80})["'」”]""", text
        )
        if quoted:
            return set(quoted)
        literal = re.search(r"(?:用|拿|换成)\s+([a-zA-Z0-9]{2,12})\s+(?:来)?(?:演示|模拟)", text)
        if (
            literal
            and not _NUMBERED.search(literal[1])
            and literal[1].lower() not in ("lru", "lfu", "bfs", "dfs", "dp", "dijkstra")
        ):
            return {literal[1]}
        return set()
    # Do not turn names like 字符串解码 or 滑动窗口最大值 into literal inputs.
    text = _STRING_TITLES.sub("，", text).replace(ANIMATIONS[3], "最长子串")
    text = _NUMBERED.sub("，", text)
    text = re.sub(r"(?:编号\s*)?[0-9]+\s*(?:个|步|轮|次|遍|道题|号题|题)", "，", text)
    values = set()
    for match in _STRING.finditer(text):
        value = next(v for v in match.groups() if v is not None)
        if match[3] is not None or match[4] is not None:
            if value.endswith(("窗口", "滑窗", "动画", "最长子串", "原题", "例子", "双指针")):
                continue
            if value.casefold() in _NAMES:
                continue
        if match[5] is not None and value.casefold() in ("lru", "lfu"):
            continue
        prefix = text[max(0, match.start() - 16) : match.start()]
        if re.search(r"(?:换成|改成|改为)\s*$", prefix) or match[0].startswith(
            ("换成", "改成", "改为")
        ):
            values.clear()
        values.add(value)
    return values


def custom_requested(text: str) -> bool:
    """Veto fixed presets when the learner specifies their own data or method."""
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    if _REJECT_PRESET.search(text) or _METHOD.search(text):
        return True
    # Only ignore data belonging to the separate chart, never the player's
    # own arguments (e.g. “先用 k=4 演示原题动画，再附表格”).
    player = re.search(r"(?:先|同时|也|另).{0,24}原题动画", text)
    chart = re.search(r"表格|柱图|柱状图|步骤序列", text)
    if player and chart:
        if chart.start() < player.start():
            text = text[player.start() :]
        elif chart.start() >= player.end():
            text = text[: player.end()]
    if _CUSTOM.search(text) or _arrays(text) or _strings(text) or _TARGET.search(text):
        return True
    change = _SWITCH.search(text)
    if change:
        destination = text[change.end() :].strip()
        return not (
            _NUMBERED.match(destination)
            or destination.startswith(("原题动画", "默认动画", "预设动画"))
            or intended_problem(destination) is not None
        )
    return False


def matches_input(text: str, block: dict) -> bool:
    """Check explicit literals in a normalized block. Other blocks may show derived data."""
    if block.get("type") not in ("example", "animation"):
        return True
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    problem = intended_problem(text)
    actual = (
        block.get("problem_id")
        if block["type"] == "animation"
        else PROBLEM_BY_KIND.get(block.get("kind"))
    )
    if problem is not None and problem != actual:
        return False
    # An explicit ID is checked by the route, but cannot erase a conflicting
    # named cache policy. LFU itself uses LRU as a tie-breaker.
    if actual in (146, 460) and _NUMBERED.search(text):
        policy = _TIE_BREAK.sub("", text) if actual == 460 else text
        if any(_NAMES[m[0].lower()] != actual for m in _ALIAS.finditer(policy)):
            return False
    if "input" not in block:
        return not custom_requested(text)
    if _METHOD.search(text):
        return False
    arrays = _arrays(text)
    strings = _strings(text)
    data = block["input"]
    if arrays and not any(
        all(len(n) <= 10 for n in values) and data == [int(n) for n in values] for values in arrays
    ):
        return False
    if strings and (not isinstance(data, str) or data not in strings):
        return False
    targets = _TARGET.findall(text)
    if targets:
        return block.get("kind") == "binary_search" and any(
            len(target) <= 10 and block["target"] == int(target) for target in targets
        )
    return True
