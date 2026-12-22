"""Conservative checks on the current question, independent of prior selections."""

import re
import unicodedata

from packages.core.animation_catalog import ANIMATIONS

_NUMBERED = re.compile(
    r"(?:#|力扣|题号|(?<![a-z])(?:lc|leetcode|problem|exercise))\s*[:#]?\s*\d"
    r"|(?:第\s*|(?<!\d))\d+\s*(?:道|号)?题",
    re.I,
)
_NAMES = {"".join(name.split()).casefold(): pid for pid, name in ANIMATIONS.items()}
_NAMES.update(lru=146, lfu=460)
# Longest first so e.g. 最短单词距离 III does not also select I and II.
_TITLE = re.compile("|".join(map(re.escape, sorted(_NAMES, key=len, reverse=True))))
_BEFORE = re.compile(
    r"(?:^|[^\w]|演示|展示|播放|打开|讲解|解释|看看|看|讲讲|讲|用|学|问|换成|换到|改成|改为|"
    r"切到|切换到|关于|一下|这个|那个|题目|动画|和|与|或|对比|比较)$"
)
_AFTER = re.compile(
    r"(?:$|[^\w]|的|题目|这题|这道题|原题|动画|演示|图解|怎么|如何|为什么|为何|是什么|"
    r"算法|做法|过程|思路|代码|解法|中|里|吧|吗|呢)"
)
_ALIAS = re.compile(r"(?<![a-z0-9_])(?:lru|lfu)(?![a-z0-9_])", re.I)


def intended_problem(text: str) -> int | None:
    """Infer a single named exercise only. Explicit IDs belong to the route."""
    text = unicodedata.normalize("NFKC", text)
    if _NUMBERED.search(text):
        return None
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
    r"(?:目标值?|(?<![a-z])target|查找|寻找|找|搜索)\s*(?:为|是|=|:)?\s*"
    r"([+-]?[0-9]+)(?![0-9]|\.[0-9])",
    re.I,
)
_STRING = re.compile(
    r"""["'「“]([A-Za-z0-9\u4e00-\u9fff]{0,80})["'」”]"""
    r"|(?:(?:字符串|输入串|字串|输入)\s*(?:为|是|=|:)|(?<![a-zA-Z])s\s*[=:])\s*"
    r"([A-Za-z0-9\u4e00-\u9fff]{1,80}?)(?=$|[^\w]|演示|进行|计算|求解|模拟)"
    r"|(?:用|按|拿|输入|换成|改成|字符串)\s*(?:字符串\s*)?"
    r"([A-Za-z0-9\u4e00-\u9fff]{1,80}?)(?=\s*(?:来|进行|动态|逐步)?(?:演示|模拟|跑一遍|做例子))"
    r"|(?:用|按|拿|输入|换成|改成|字符串|滑窗|滑动窗口|最长子串)\s*"
    r"([A-Za-z0-9]{1,80})(?![A-Za-z0-9_])"
)
_WINDOW = re.compile(
    r"滑窗|滑动窗口|无重复字符|最长子串|字符串|(?:#|lc|力扣)\s*0*3(?!\d)|第\s*0*3\s*题"
    r"|(?<![a-z])s\s*[=:]",
    re.I,
)
_STRING_TITLES = re.compile(
    "|".join(re.escape(t) for t in ANIMATIONS.values() if _WINDOW.search(t) and t != ANIMATIONS[3])
)
_CUSTOM = re.compile(
    r"自定义|自选数据|(?:别|不用|不要)(?:用|播放)?(?:原题|预设|默认)"
    r"|(?:用|按|换|拿|试|输入|改|看|数组|初始值|序列|字符串).{0,16}[「“][^\n」”]{0,150}[」”]"
    r"|(?:用|按|拿|试|输入|数组|初始值|序列|字符串)\s*\[[^\]\n]{0,150}\]"
    r"|(?:采用|使用|请用|要求用|指定|换用|用)\s*(?:一个)?(?:大顶堆|小顶堆|最大堆|最小堆|优先队列|桶排序)"
    r"|(?:容量|上限|大小|capacity)\s*(?:为|=|是|成|改成|改为|:)?\s*\d+"
    r"|(?:设|取|用)\s*(?:为|=|是|成|改成|改为)?\s*\d+\s*(?:的|来|演示|$)"
    r"|(?:压入|入栈|推入|插入|依次访问|依次放入|push\s*\()\s*[+-]?\d+",
    re.I,
)


def _arrays(text: str) -> set[tuple[str, ...]]:
    return {
        tuple(re.findall(r"[+-]?[0-9]+", match[1] or ""))
        for match in _ARRAY.finditer(text)
        if not _RANGE.search(text[max(0, match.start() - 16) : match.start()])
    }


def _strings(text: str) -> set[str]:
    if not _WINDOW.search(text):
        # A standalone substitution need not repeat the current exercise name.
        quoted = re.findall(
            r"""(?:用|拿|输入|换成)\s*["'「“]([A-Za-z0-9\u4e00-\u9fff]{0,80})["'」”]""", text
        )
        if quoted:
            return set(quoted)
        literal = re.search(r"(?:用|拿|换成)\s+([a-z0-9]{2,12})\s+(?:来)?(?:演示|模拟)", text)
        if literal and literal[1] not in ("lru", "lfu", "bfs", "dfs", "dp", "dijkstra"):
            return {literal[1]}
        return set()
    # Do not turn names like 字符串解码 or 滑动窗口最大值 into literal inputs.
    text = _STRING_TITLES.sub("，", text).replace(ANIMATIONS[3], "最长子串")
    values = set()
    for match in _STRING.finditer(text):
        value = next(v for v in match.groups() if v is not None)
        if match[3] is not None and (
            value.endswith(("窗口", "滑窗", "动画", "最长子串", "原题", "例子"))
            or _NUMBERED.search(value)
        ):
            continue
        values.add(value)
    return values


def custom_requested(text: str) -> bool:
    """Veto fixed presets when the learner specifies their own data or method."""
    text = unicodedata.normalize("NFKC", text)
    if re.search(r"(?:先|同时|也|另).{0,16}原题动画", text) and re.search(
        r"表格|柱图|柱状图|步骤序列", text
    ):
        return False
    if _CUSTOM.search(text) or _arrays(text) or _strings(text) or _TARGET.search(text):
        return True
    change = re.search(r"换成|改用", text)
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
    if block["type"] == "animation":
        problem = intended_problem(text)
        if problem is not None and problem != block.get("problem_id"):
            return False
    if "input" not in block:
        return not custom_requested(text)
    text = unicodedata.normalize("NFKC", text)
    arrays = _arrays(text)
    strings = _strings(text)
    if len(arrays) == 1 and not strings:
        values = next(iter(arrays))
        if any(len(n) > 10 for n in values) or block["input"] != [int(n) for n in values]:
            return False
    if len(strings) == 1 and not arrays and block["input"] != next(iter(strings)):
        return False
    if block.get("kind") == "binary_search":
        targets = set(_TARGET.findall(text))
        if len(targets) == 1:
            target = next(iter(targets))
            return len(target) <= 10 and block["target"] == int(target)
    return True
