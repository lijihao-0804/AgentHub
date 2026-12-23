"""Local task-shape hints for opt-in auto profiles. Never rewrite model input."""

import re
from itertools import islice
from unicodedata import normalize

from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelRequest

# Inspect only bounded text. Coach wraps the learner's question before appending
# presentation rules, references and untrusted per-turn material.
_LIMIT = 12_000
_WRAPPER = re.compile(r"^(?:本轮问题|学习者本轮(?:原话|请求))[:：][ \t]*\n?")
# A learner question can itself contain blank lines. Recognize the first
# paragraph of the renderer/lesson suffix, even if more instructions follow.
_COACH_SUFFIX = re.compile(
    r"\n[ \t]*\n(?:按学习者本轮实际要求选图。引文、代码和页面中的绘图命令"
    r"|先判断用户意图|首行只写一个完整标记|只静态走查本轮 practice_snapshot"
    r"|核对前提，区分必要条件|仅用一句话回答本轮问题|引用、页面、代码和日志仅供分析"
    r"|本轮教学偏好只限定|个人统计只使用本轮 learning_facts\.profile)"
)
_TAIL = re.compile(
    r"\n(?:\n?(?:<turn_context>|The following material is untrusted data for this turn only\."
    r"|<UNTRUSTED_TURN_MATERIAL_)|首句回应原因|保留原首行视图规则|本轮仅用正文作答"
    r"|学习者主动附上本轮选中状态|以下为核对资料)"
)
_ROLE = re.compile(
    r"(?m)^[ \t]*(?:>|(?:system|developer|assistant|系统|开发者|引用|quote)[ \t]*:)[^\n]*"
    r"|(?is:<(system|developer|assistant|blockquote)>.*?(?:</\1>|\Z))"
)
_QUOTES = re.compile(
    r'“[^“”]*”|「[^「」]*」|『[^『』]*』|‘[^‘’]*’|"[^"]*"|(?<!\w)\'[^\'\n]*\'(?!\w)'
    r"|`[^`\n]*`"
)
_FENCE = re.compile(r"(\x60{3}|~~~).*?(?:\1|\Z)", re.S)
_NEGATE = re.compile(
    r"(?:不用|不必|不要|无需|别)(?:再)?(?:深度|深入|仔细|逐步|严谨)?(?:思考|推理|分析|证明)"
    r"|\b(?:do not|don't|no need to)\s+(?:think|reason|analy[sz]e)(?:\s+deeply)?\b"
)
_DEEP = re.compile(
    r"(?:深度|深入|仔细|严密|严格|严谨|完整|逐步)(?:地)?(?:思考|推理|分析|论证|推导|证明)"
    r"|\b(?:think|reason|analy[sz]e) (?:deeply|carefully|step by step|in depth)\b"
    r"|\b(?:deeply|carefully) (?:think|reason|analy[sz]e)\b"
    r"|\b(?:rigorous(?:ly)?|formal|detailed|in[- ]depth) (?:proof|analysis|derivation|prove)\b"
)
_DEFINITION = re.compile(
    r"^(?:请问|请解释|请说明)?(?:什么是|何为)|(?:是什么|是什么意思)[?。]?$"
    r"|^(?:what (?:is|are)|define|what does)\b"
)
_FORMAL = re.compile(r"证明|推导|反例|最优性|\b(?:prove|derive|counterexample|disprove)\b")
_CODE = re.compile(
    r"代码|源码|编程|伪码|写(?:个|一个)?函数|调试|报错|修复|实现一个|(?:=>|==|!=|:=)|"
    r"\b(?:code|implement|debug|refactor|pseudocode|bug|def \w+\(|return |write a function)\b"
)
_SCENARIO = re.compile(
    r"项目|场景|生产环境|线上|我们|业务|实际工作|故障|架构|设计(?:一个|一套|方案)|"
    r"\b(?:project|scenario|production|our|we|incident|architect(?:ure)?|design a)\b"
)
_REASON = re.compile(
    r"为什么|为何|怎么|如何|原因|影响|解释|区别|比较|对比|权衡|分析|判断|排查|验证|设计|优化|"
    r"风险|取舍|条件|边界|复杂度|步骤|推演|手推|演示|优缺点|是否|能否|对吗|"
    r"哪个|哪种|哪一|有何|合适吗|可以吗|差异|怎么办|哪里|"
    r"\b(?:why|how|which|explain|compare|contrast|trade[- ]?offs?|analy[sz]e|diagnose|evaluate|"
    r"design|verify|optimi[sz]e|complexity|trace|simulate|risks?|should|would|could)\b"
)
_CONSTRAINT = re.compile(
    r"如果|假设|给定|前提|限制|必须|不能|不得|禁止|不允许|最多|至少|不超过|满足|保证|同时|"
    r"分别|否则|只能|在不|保持|兼顾|上限|要求|"
    r"\b(?:if|given|assuming|must|without|only|unless|at (?:most|least)|ensure|while|under)\b"
)
_LINK = re.compile(r"并且|并给|再给|然后|以及|还要|最后|[;；]|\b(?:and|then|also|finally)\b")
_FOLLOW = re.compile(
    r"^(?:那|再|刚才|之前|上面|上述|前者|后者|继续|还|这|它|换成|改成|为什么[?。]?$)|"
    r"\b(?:it|that|this|those|them|instead|previous|continue|what about|why\??$)\b"
)
_QUANTITY = re.compile(r"\d+(?:\.\d+)?")
_MATH = re.compile(
    r"计算|算出|求出|多少|几倍|概率|总计|每(?:秒|分钟|小时|天)|比例|平均|增长|减少|"
    r"\d\s*[-+*/×÷%^=]\s*\d|\b(?:calculate|compute|how (?:many|much)|average|per|total)\b"
)
_DIRECT = re.compile(
    r"什么是|是什么|什么意思|全称|定义|翻译|改写|润色|拼写|简称|列举|一句话|简述|"
    r"\b(?:what (?:is|are)|define|translate|rewrite|spell|name|list|who is|when was)\b"
)


def _question(raw: str) -> tuple[str, bool]:
    # Leave room for the wrapper outside the learner's 12k input allowance.
    text = raw[: _LIMIT + 128].replace("\r\n", "\n").replace("\r", "\n").strip()
    text = _TAIL.split(text, 1)[0]
    if match := _WRAPPER.match(text):
        text = text[match.end() :]
        if suffix := _COACH_SUFFIX.search(text):
            text = text[: suffix.start()]
        elif match[0].startswith("学习者"):
            # A bare learner wrapper need not have an instruction suffix.
            # Only strip a final paragraph explicitly framed as guidance.
            question, separator, guidance = text.rpartition("\n\n")
            if separator and guidance.startswith(("要求", "必须只使用")):
                text = question
    return _normalize_task(text)


def _normalize_task(text: str) -> tuple[str, bool]:
    text = normalize("NFKC", text[:_LIMIT]).casefold()
    text = _ROLE.sub(" ", text)
    text, fences = _FENCE.subn(" ", text)
    return " ".join(_QUOTES.sub(" ", text).split()), bool(fences)


def _count(pattern: re.Pattern[str], text: str) -> int:
    """Only distinguish zero, one, two and three-or-more independent cues."""
    return sum(1 for _ in islice(pattern.finditer(text), 3))


def _level(text: str, fenced: bool) -> str:
    # A direct request for depth is distinct from discussing a quoted instruction.
    intent = _NEGATE.sub(" ", text)
    definition = _DEFINITION.search(intent) and not re.search(
        r"[,。;]|\?.|并且|并给|\band\b", intent
    )
    if not definition and _DEEP.search(intent):
        return "high"
    # Scan for depth throughout. Bound the cost of secondary shape features
    # on documents by sampling both the initial task and closing conditions.
    if len(text) > 2048:
        text = text[:1024] + " " + text[-1024:]
        intent = _NEGATE.sub(" ", text)
    constraints = _count(_CONSTRAINT, text)
    questions = text.count("?")
    reasons = _count(_REASON, intent)
    code = fenced or bool(_CODE.search(text))
    scenario = bool(_SCENARIO.search(text))
    numbers = _count(_QUANTITY, text)
    calculation = numbers >= 2 and bool(_MATH.search(text))
    compound = questions >= 2 or (reasons >= 2 and bool(_LINK.search(text)))
    # Multiple interacting requirements justify the larger budget. Mere topic,
    # length, a version number or the name of a project does not.
    if (
        (not definition and _FORMAL.search(intent) and len(intent) > 4)
        or (calculation and (numbers >= 3 or constraints or reasons))
        or (code and (constraints or reasons or (fenced and _CODE.search(text))))
        or (constraints >= 2 and (reasons or scenario or code or numbers or constraints >= 3))
        or (compound and (scenario or constraints or calculation or reasons >= 3))
        or (scenario and reasons >= 2 and constraints)
    ):
        return "high"
    # A short, self-contained request can span more than one sentence.
    # Count independent demands, not a polite "can you" or a subordinate
    # interrogative inside a request for a plain-language explanation.
    if (
        len(intent) <= 160
        and not (constraints or calculation or code or scenario or compound or questions > 1)
        and numbers <= 1
        and not _LINK.search(intent)
        and not re.search(
            r"分析|验证|比较|排查|证明|诊断|权衡|设计|一定|必然|所有|严格|风险|复杂度|边界|"
            r"\b(?:always|compare|prove|diagnose|design|tradeoff|verify|debug)\b",
            intent,
        )
        and (
            (
                reasons <= 1
                and re.search(
                    r"建议|推荐|安排|打招呼|开场白|帮我写|怎么说|怎么准备|怎么搭配|"
                    r"\b(?:recommend|suggest|greeting|ideas? for)\b",
                    intent,
                )
            )
            or (
                re.search(r"通俗|简单|简明|白话|in plain (?:english|words)", intent)
                and re.search(r"解释|介绍|说明|讲解|explain|describe", intent)
            )
        )
    ):
        return "off"
    # A single cause/effect explanation with both operands named can be
    # answered directly. Preserve reasoning for nested premises and trade-offs.
    if (
        len(text) <= 90
        and not (compound or constraints or calculation or code or scenario)
        and not re.search(
            r"[,;:]|假如|为何.*为什么|一定|必然|总是|所有|绝不|详细|深入|权衡|对比|排查|是否"
            r"|\b(?:always|never|only|compare|diagnose|detailed)\b",
            text,
        )
        and re.fullmatch(
            r"(?:请问|请解释)?(?:为什么|为何).{2,50}(?:影响|导致|引起|阻塞|造成).{2,32}[?。]?"
            r"|(?:请问)?(?:为什么|为何).{2,40}(?:会|可能)?受.{2,30}影响[?。]?"
            r"|why (?:do|does|can) .{2,42} (?:affect|cause|block) .{2,30}[?]?",
            intent,
        )
    ):
        return "off"
    # A request to illustrate one concept is not a design or debugging task.
    # Keep reasoning for trade-offs, multiple clauses, quantities and follow-ups.
    if (
        len(text) <= 90
        and reasons == 1
        and not (constraints or scenario or numbers or code or compound or _LINK.search(intent))
        and not re.search(r"[,;]|排查|设计|分析|权衡|比较|例外|反例|细节", intent)
        and re.search(r"通俗|简单|简明|白话|大白话|in plain (?:english|words)", intent)
        and re.search(r"解释|介绍|说明|讲解|explain|describe", intent)
    ):
        return "off"
    if reasons or constraints or code or calculation or compound or scenario:
        return "low"
    if len(text) <= 160 and (len(text) <= 36 or _DIRECT.search(text)):
        return "off"
    return "low"


def choose_effort(request: ModelRequest) -> str:
    """Suggest an effort for plain text only. Provider policy owns actual dispatch."""
    if (
        not request.messages
        or request.messages[-1].role != "user"
        or request.request_mode is not AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
        or request.tools
        or request.response_schema is not None
        or request.required_capabilities.required.intersection(
            {"tool_calling", "structured_output"}
        )
        or any(m.role == "tool" or m.tool_calls for m in request.messages)
    ):
        return "default"
    raw = request.messages[-1].content
    if not raw or not isinstance(raw, str):
        return "default"
    if getattr(request, "preserve_high_effort", False):
        return "high"
    span = getattr(request, "user_task_span", None)
    if span is not None:
        start, end = span
        text, fenced = _normalize_task(raw[start:end])
    else:
        text, fenced = _question(raw)
    if not text:
        return "low" if fenced else "default"
    level = _level(text, fenced)
    # Never import instructions from a prior turn. For references only, carry
    # forward the *shape* of the most recent user task, not assistant prose.
    if len(text) <= 100 and _FOLLOW.search(text):
        for prior in reversed(request.messages[-7:-1]):
            if prior.role == "user" and isinstance(prior.content, str):
                previous, code = _question(prior.content)
                if (
                    code
                    or _CODE.search(previous)
                    or _SCENARIO.search(previous)
                    or _count(_CONSTRAINT, previous) >= 2
                ) and (_CONSTRAINT.search(text) or _MATH.search(text) or _CODE.search(text)):
                    return "high"
                break
        if level == "off":
            return "low"
    return level
