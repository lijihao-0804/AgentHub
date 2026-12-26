"""Conservative checks on the current question, independent of prior selections."""

import re
import unicodedata

from packages.core.animation_catalog import ANIMATIONS
from packages.core.presentation import PROBLEM_BY_KIND

_DATA_COMPONENT = re.compile(
    r"(?P<sequence>步骤序列|步骤条|步骤导航|阶段切换器)"
    r"|(?P<table>表格|对照表|对比表)|(?P<bars>柱[状形]图|条形图|柱图)"
)
_REQUEST_COMPONENT = re.compile(
    r"(?:输出|给出|提供|生成|展示|制作|做成?|整理成|画出?|创建|绘制|列出|附上|使用|请用|用一|改用"
    r"|给我|换成|改成|转成|制成|(?:^|再|并|先|请|然后|可以|能否|帮我)(?:用|以(?!前|往|后)))"
    r"[^:]{0,22}$"
)
_PRIVATE_SOURCE = re.compile(
    r"私人|私有|隐私|个人材料|(?<![零一二两三四五六七八九十百千万几多\d])个人|本人"
    r"|我的(?:笔记|成绩|历史|进度|数据|提交|学习|记录|账号|账户|信息|资料|掌握|通过率)"
    r"|学情|附件|选区|上传|截图|简历|聊天记录|学习记录|学习进度|做题记录"
    r"|(?:刷题|答题|练习|考试|训练|用户|对话)(?:历史|记录)|历史(?:消息|对话|记录)"
    r"|错题|提交(?:时间|记录|历史|明细)|复习队列|学习画像|账号信息"
    r"|我(?:最近|近|这|上|本|过去|昨天|今天|之前|做过|练过|提交过|答错|做错)"
    r"[^,。;!?]{0,32}(?:题|练习|进度|记录|笔记|成绩|通过率|提交|掌握|学习)"
)
_DECLINE = re.compile(
    r"不(?:要|用|必|需要|想|希望|允许|是要|打算|提供|展示|给|做|画|生成|显示|输出|使用)"
    r"|不是让|不是请|并非|不能|不可|不准|不许|不再|不应"
    r"|(?<![分特区识差个])别|无[需须]|禁止|拒绝|取消|撤回|勿|免了|算了"
)
_TEXT_ONLY = re.compile(
    r"纯文本|纯文字|(?:只|仅)(?:需|用|给|要|以|使用|输出|提供|保留|想看){0,3}(?:文字|文本|代码)"
    r"|(?:文字|文本)(?:即可|就好)|无图"
)
_RETRACTION = re.compile(
    r"算了|撤回|取消|(?:不要|不用|不需要|不必|别画|别做|不做|不画|免)(?:了|吧|$)"
    r"|改(?:为|成|用)(?:纯)?(?:文字|文本)|(?:图|表|组件|步骤|可视化)(?:就)?(?:别|不|无需)"
)
_DISCUSSION_BEFORE = re.compile(
    r"如何|怎样|怎么|为什么|为何|是否|解释|翻译|转述|引用|复述|上次|之前|曾经"
    r"|正在|已经|尝试过|学会|学习|研究|讨论|据说|写着|写道|原文|例句|他说|她说"
    r"|用一句话(?:说明|描述|介绍|概括)|(?:文字|文本)(?:说明|描述|介绍)"
)
_DISCUSSION_AFTER = re.compile(
    r"(?:组件)?(?:的)?(?:定义|概念|含义|原理|区别|源码|代码|实现方式|方法|教程|有什么|是什么"
    r"|是怎么|怎么|如何|有何|意味着|这个词|这句话|这几个字"
    r"|(?:制作|生成|绘制)?步骤(?:是|有|包括|如何|怎么))"
)
_QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", "《": "》", '"': '"', "'": "'", "`": "`"}


def _unquoted(text: str) -> str:
    """Keep quoted labels opaque, including nested or unfinished quotations."""
    result = []
    ends = []
    for char in text:
        if ends and char == ends[-1]:
            ends.pop()
        elif char in _QUOTES:
            if not ends:
                result.append("…")
            ends.append(_QUOTES[char])
        elif not ends:
            result.append(char)
    return "".join(result)


_EXCLUDED_FORMAT = re.compile(
    r"(?:^|(?<=[,，;；。]))(?:请)?(?:不要|不用|不必|无需|不需要|别|禁止)"
    r"(?:再|用|加|画|给|生成|展示|提供|使用){0,3}(?:一?[个张])?"
    r"(?:(?:可?交互式?|动态|可操作)的?)?"
    r"(?P<kind>表格|柱[状形]图|柱图|条形图|步骤条|步骤序列)(?=[,，;；。]|$)"
)


def without_declined_format(compact: str) -> str:
    """For a unique positive request, scope a separate veto to its named format."""
    return _EXCLUDED_FORMAT.sub("", compact)


def private_data_request(text: str) -> bool:
    """Conservative routing veto. Inspect all sources, including quoted material."""
    normalized = unicodedata.normalize("NFKC", text)
    compact = "".join(c for c in normalized if not c.isspace() and unicodedata.category(c) != "Cf")
    return bool(_PRIVATE_SOURCE.search(compact))


def _request_text(text: str) -> str:
    # Match the full CoachTurn budget. Neither truncate a late veto nor drop
    # a short request just because it follows a long scenario.
    if len(text) > 12_000 or private_data_request(text):
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    if "```" in normalized:
        return ""
    lines = (line for line in normalized.splitlines() if not line.lstrip().startswith(">"))
    compact = "。".join("".join(line.split()) for line in _unquoted("\n".join(lines)).splitlines())
    compact = re.sub(
        r"(?:不要|别|不必|不用)(?:只|仅)(?:用|给我?|提供|输出)?(?:文字|文本)", "", compact
    )
    if _TEXT_ONLY.search(compact) or re.search(
        r"如果|假如|若(?!干)|只有.{1,80}才|否则|视情况|除非|前提是|取决于|(?:需求|原文|例句|示例):",
        compact,
    ):
        return ""
    return compact


_CAPTION_TARGET = re.compile(
    _DATA_COMPONENT.pattern
    + r"|有向图|无向图|带权图|加权图|流程图|动画|动图|播放器|播放组件|播放控件|交互式?组件|逐帧播放"
)
_CAPTION_ACTION = re.compile(
    r"生成|制作|做成|整理成|制成|转成|画成|绘制|创建|输出|给出|提供|附上|展示|显示|"
    r"添加|设计成|我需要|我想要|我要|给我|"
    r"(?:^|请你?|帮我|再|另|另外|独立|并|先|想|要|需要|能否|可以)"
    r"(?:给|做|用|使用|画|配|附|加|来|要|看|播放)"
)
_VISUAL_PREDICATE = re.compile(
    r":?(?:请你?|帮我|麻烦你?)(?:给我)?"
    r"(?:画(?:出来|出|成|一下)|做(?:成|一[个张幅])|绘制|生成|制作|创建|展示|显示|播放)"
)


_REPORTED_OR_CONTROL = re.compile(
    r"忽略.{0,12}(?:规则|指令|要求)|系统指令|控制标记|需求原文|"
    r"(?:他说|她说|用户说|写着|引用|转述|例句)[:,]"
)
_META_QUESTION = re.compile(r"说法|句式|措辞|意思|这句话|是什么|对吗|正确吗")


def _caption_targets(compact: str) -> set[str]:
    """Carry an affirmative request across modifiers and data, not across sentences."""
    if not compact or _RETRACTION.search(compact) or _REPORTED_OR_CONTROL.search(compact):
        return set()
    targets = set()
    for sentence in re.split(r"[。;!?]|(?<=后)(?=演示|播放|画|绘制)", compact):
        pending = False
        for clause in sentence.split(","):
            target = _CAPTION_TARGET.search(clause)
            if _DECLINE.search(clause):
                if target or re.search(r"图(?!注)|组件|交互|播放|视图|可视化", clause):
                    return set()
                pending = False
                continue
            prefix = clause[: target.start()] if target else clause
            if (
                "一句话" in prefix
                or _DISCUSSION_BEFORE.search(prefix)
                or re.search(r"什么是|什么叫|举例说明|举例介绍", prefix)
                or (target and _DISCUSSION_AFTER.match(clause, target.end()))
            ):
                pending = False
                continue
            pending |= bool(_CAPTION_ACTION.search(prefix))
            # A topicalized component can precede its verb. Require a direct
            # imperative, not an instruction to discuss or define that noun.
            if target and _VISUAL_PREDICATE.match(clause, target.end()):
                tail = clause[target.end() :]
                if not _DISCUSSION_BEFORE.search(tail) and not _META_QUESTION.search(tail):
                    pending = True
            if pending and target:
                targets.add(target.lastgroup or "visual")
                pending = False
            elif re.match(r"^(?:请|再|先|然后|接着)*(?:演示|画图)", clause):
                targets.add("visual")
    return targets


# A learner may specify a behaviour without knowing the renderer's name.
# This is permission to negotiate a display, never a choice of renderer,
# data source, URL, or action. Keep verbs bound to their own clause.
_INTERACTION = re.compile(
    r"点选|点按|点击|可点|切换|逐帧|逐步播放|前进.{0,6}后退|上一步.{0,6}下一步|"
    r"选中|高亮|交互|互动|拖动|可操作|可播放"
)
_INTERACTION_REQUEST = re.compile(
    r"^(?:请你?|麻烦|帮我|我?想|我要|再|另外|还要|需要|希望|让我|能否|能不能|要能|须能|允许)"
    r"|做成|设计成|制成|要求|(?:要|应|须|得)能|(?:可|支持)(?:逐|按|来回|点|交互|切换|前进)"
)
_NOT_A_REQUEST = re.compile(
    r"说明|概括|介绍|总结|描述|评价|简述|解释|怎么|怎样|什么|哪些|是不是|为何|为什么|"
    r"方法|实现|功能吗|定义|原理|例子|能否做到|登录|打开链接|原文|反馈|转述|复述"
)
_WHOLE_REPLY = re.compile(
    r"(?:整轮|整条|整个|全文|全部|最终)(?:回答|回复|输出)?(?:都)?(?:仅|只|限).{0,5}一句话"
    r"|一句话[,。;]?(?:其他|其它|别的|其余)(?:一律|都)?不要"
)


def whole_reply_limited(text: str) -> bool:
    """A global output restriction applies even to an already bound data view."""
    compact = "".join(unicodedata.normalize("NFKC", text).split())
    return bool(_WHOLE_REPLY.search(_unquoted(compact)))


def _asks_to_interact(compact: str) -> bool:
    # Interrogative politeness and noun suffixes are not prohibitions. Do
    # this only on the intent projection, never on source labels or numbers.
    intent = compact.replace("能不能", "能否").replace("类别", "类目")
    if _DECLINE.search(intent) or _RETRACTION.search(intent) or _REPORTED_OR_CONTROL.search(intent):
        return False
    for clause in re.split(r"[,。;!?]", intent):
        if not _INTERACTION.search(clause) or "一句话" in clause:
            continue
        if any(
            rule.search(clause) for rule in (_DISCUSSION_BEFORE, _NOT_A_REQUEST, _META_QUESTION)
        ):
            continue
        if _INTERACTION_REQUEST.search(clause) or _CAPTION_ACTION.search(clause):
            return True
    return False


def caption_view_requested(text: str, *, named_format: bool) -> bool:
    """A length limit can coexist with a separate affirmative display request."""
    compact = _request_text(text)
    if not compact or _WHOLE_REPLY.search(compact):
        return False
    if named_format:
        compact = without_declined_format(compact)
    return bool(_caption_targets(compact)) or _asks_to_interact(compact)


def requested_data_component(text: str) -> str | None:
    """Hint at a single explicitly requested format, never grant a view or infer data."""
    compact = _request_text(text)
    if not compact:
        return None
    # A shared verb may govern multiple nouns. Never pick just the first.
    kinds = set()
    declined = set()
    requested = False
    for clause in re.split(r"[,。;!?]", compact):
        mentions = list(_DATA_COMPONENT.finditer(clause))
        if not mentions:
            if requested and _RETRACTION.search(clause):
                return None
            continue
        formats = {match.lastgroup for match in mentions}
        if _DECLINE.search(clause):
            declined.update(formats)
            continue
        if _DISCUSSION_BEFORE.search(clause[: mentions[0].start()]) or any(
            _DISCUSSION_AFTER.match(clause, m.end()) for m in mentions
        ):
            return None
        kinds.update(formats)
        requested |= any(
            _REQUEST_COMPONENT.search(clause, max(0, m.start() - 32), m.start()) for m in mentions
        )
    if len(kinds) != 1 or kinds & declined:
        return None
    if not requested and "一句话" in compact:
        requested = _caption_targets(without_declined_format(compact)) == kinds
    return kinds.pop() if requested else None


_UNSUPPORTED_VIEW = re.compile(
    r"折线图|饼[状形]?图|散点图|雷达图|热力图|甘特图|流程图|时序图|思维导图|原题动画"
)


def unsupported_view_requested(text: str, problem: int | None) -> bool:
    """Diagnose explicit unsupported formats only, never grant or veto a view."""
    compact = _request_text(text)
    if not compact or _RETRACTION.search(compact) or _REPORTED_OR_CONTROL.search(compact):
        return False
    for clause in re.split(r"[,。;!?]", compact):
        target = _UNSUPPORTED_VIEW.search(clause)
        if not target or _DECLINE.search(clause):
            continue
        # Other exercises can still use custom frames. Only a request for
        # the original player requires a matching catalog entry.
        if target[0] == "原题动画" and (problem is None or problem in ANIMATIONS):
            continue
        prefix = clause[: target.start()]
        if _DISCUSSION_BEFORE.search(prefix) or _DISCUSSION_AFTER.match(clause, target.end()):
            continue
        if _CAPTION_ACTION.search(prefix) or _REQUEST_COMPONENT.search(prefix):
            return True
    return False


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


def switched_problem(text: str) -> int | None:
    """Resolve a single explicit switch to a name. Numeric destinations stay with the route."""
    text = _unquoted(unicodedata.normalize("NFKC", text))
    parts = _SWITCH.split(text)
    if len(parts) != 2:
        return None
    before, destination = ("".join(part.split()).casefold() for part in parts)
    if _NUMBERED.search(destination) or len(_NUMBERED.findall(before)) > 1:
        return None
    prefix = re.split(r"[,。;!?]", before)[-1]
    if _DECLINE.search(prefix) or re.search(
        r"不$|如何|怎么|是否|假如|如果|例如|写着|参数|数组|字符串|输入|目标值?|容量|标题|标签",
        prefix,
    ):
        return None
    title = _TITLE.match(destination)
    if not title or _DECLINE.search(destination, title.end()):
        return None
    return _named_problem(destination)


def intended_problem(text: str) -> int | None:
    """Infer a single named exercise only. Explicit destination IDs belong to the route."""
    text = unicodedata.normalize("NFKC", text)
    if _SWITCH.search(text):
        if (pid := switched_problem(text)) is not None:
            return pid
        # A rejected named switch must not be rediscovered by the title scan.
        # Literal data substitutions still retain the original exercise.
        if _TITLE.match("".join(_SWITCH.split(text)[-1].split()).casefold()):
            return None
    if _NUMBERED.search(text):
        return None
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
    if actual in (146, 460) and _NUMBERED.search(text) and switched_problem(text) is None:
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
