"""Local task-shape hints for opt-in auto profiles. Never rewrite model input."""

import re
from itertools import islice
from unicodedata import normalize

from packages.core.definition_intent import is_definition_request
from packages.core.measurement_intent import measurement_audit
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelRequest

# Inspect only bounded text. Coach wraps the learner's question before appending
# presentation rules, references and untrusted per-turn material.
_LIMIT = 12_000
_WRAPPER = re.compile(r"^(?:本轮问题|学习者本轮(?:原话|请求))[:：][ \t]*\n?")
# A learner question can itself contain blank lines. Recognize the first
# paragraph of the renderer/lesson suffix, even if more instructions follow.
_COACH_SUFFIX = re.compile(
    r"\n[ \t]*\n(?:(?:按学习者本轮实际要求选图。)?引文、代码和页面中的绘图命令"
    r"|组件按原始数据生成。只写简短、独立的中文正文"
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
    r"|`[^`\n]*`|《[^《》\n]*》"
)
_FENCE = re.compile(r"(\x60{3}|~~~).*?(?:\1|\Z)", re.S)
_DEPTH = r"(?:深度|深入|认真|仔细|严密|严格|严谨|完整|逐步)(?:地|的)?"
_REASONING_TASK = r"(?:思考|推理|分析|论证|推导|证明|推演|演算|计算|验算)"
_NEGATE = re.compile(
    rf"(?:不用|不必|不要|不需要|无需|别)再?(?:{_DEPTH})?(?:{_REASONING_TASK}|纠正|修正|更正|改正)"
    r"|\b(?:do not|don't|no need to)\s+(?:think|reason|analy[sz]e)(?:\s+deeply)?\b"
)
_DEEP = re.compile(
    rf"{_DEPTH}{_REASONING_TASK}"
    r"|\b(?:think|reason|analy[sz]e) (?:deeply|carefully|step by step|in depth)\b"
    r"|\b(?:deeply|carefully) (?:think|reason|analy[sz]e)\b"
    r"|\b(?:rigorous(?:ly)?|formal|detailed|in[- ]depth) (?:proof|analysis|derivation|prove)\b"
)
_DEPTH_DIRECTIVE = re.compile(
    rf"(?:^|[,;。?!:])\s*(?:请你?|务必|麻烦你?)?先?{_DEPTH}{_REASONING_TASK}"
    r"(?!是什么|是什么意思|指什么|的(?:含义|意思|定义))"
)
_CORRECTION = re.compile(
    r"(?:算错|算反|漏算|遗漏|忽略了|不对|有误|错了|不成立|矛盾).{0,64}"
    r"(?:更正|修正|纠正|改正|纠错|重算|复算|复核|重新(?:检查|核算|计算|推|算|分析|判断))"
    r"|(?:纠正|修正|更正|重新核算).{0,32}(?:推导|结论|假设|前提|算法|计算)"
    r"|\b(?:wrong|incorrect|missed|overlooked)\b.{0,64}\b(?:recalculate|correct|recheck|revise)\b"
)
_DEFINITION = re.compile(
    r"^(?:请问|请解释|请说明)?(?:什么是|何为)|(?:是什么|是什么意思)[?。]?$"
    r"|^(?:what (?:is|are)|define|what does)\b"
)
_FORMAL = re.compile(
    r"证明(?!材料|文件|书)|推导|反例|最优性|\b(?:prove|derive|counterexample|disprove)\b"
)
_INVESTIGATE = re.compile(
    r"排查|定位|诊断|排除|验证|复现|证据|归因|根因|对照实验|因果|反推|推断|"
    r"(?:怎么|如何|怎样)(?:判断|确认|区分|证实|证明|查明)|"
    r"\b(?:diagnose|isolate|rule out|verify|reproduce|evidence|infer|causal)\b"
)
_ATTRIBUTION = re.compile(
    r"凭什么|如何认定|能认定|分清|区分.{1,32}还是|"
    r"(?:怎么|如何|怎样)(?:分别|独立|离线|在线)(?:判断|确认|区分|证实|证明|查明)"
)
# Planning how to obtain missing observations has a different cost profile
# from drawing a conclusion from a constrained set of observations. Identify
# the requested deliverable, not the technology or the length of the story.
_PROBE_PLAN = re.compile(
    r"(?:如何|怎样|怎么|该从哪|从哪|先从哪|逐一|分别|逐层|分步|一步步)"
    r"(?:进行|着手|开始|设计|安排|去|来|进一步|逐步|独立|逐层|逐一|分步|分别|依次){0,3}"
    r"(?:排查|定位|诊断|排除|复现|区分|调查|查找|取证|补采|收集证据|验证假设|验证是|对照实验)"
    r"|(?:采集|收集|补充|需要|还缺).{0,10}(?:证据|佐证|观测点)|哪些观测.{0,8}(?:区分|排除)"
    r"|(?:排查|定位|诊断|排障|复现|调查|验证|取证|观测)(?:的)?(?:思路|步骤|顺序|流程|方案|计划|路径|清单|方法|策略)"
    r"|(?:需要|还缺|先查|补充|收集|补采)(?:哪些|什么|哪.{0,3}类)(?:证据|数据|记录|日志|指标|观测)"
    r"|\b(?:how (?:would|can|should|do|to) (?:we |you |i )?"
    r"(?:diagnose|isolate|triage|investigate|troubleshoot)"
    r"|(?:diagnostic|investigation|troubleshooting) (?:plan|steps|checklist))\b"
)
# An observation plan can include an explanation of the checks. A decision
# based on those checks, or another result needed first, changes the task.
_DEPENDENT_WORK = re.compile(
    r"先.{0,6}(?:判断|判定|确定|查明|找出|分析|计算|求|推断).{1,80}(?:再|然后|接着|最后)"
    r"|(?:据此|基于此|根据.{0,16}结果|再|然后|最终|最后|接着)(?:来|进行)?"
    r"(?:判定|推断|推导|反推|归因|求解|选出|计算|比较|权衡|修正|构造|"
    r"(?:制定|设计)(?!排查|检查|观测|取证|诊断|验证))"
    r"|(?:据此|根据|结合|基于).{0,36}(?:得出|推断|确定|判定|排除|求出)"
)
_OBSERVATIONS = re.compile(
    r"(?:先|需要|应当?|要|如何|怎么|怎样)(?:去|来)?(?:看|查|收集|采集|补充)"
    r"(?:哪些|什么|哪类)?(?:指标|日志|信号|记录|数据|证据|信息)"
    r"|(?:如何|怎么|怎样)(?:验证|确认|检查).{1,24}(?:成功|有效|正常|恢复|生效|完成)"
    r"|(?:检查|观察|排查|验证)(?:清单|要点)"
)
_OVERVIEW = re.compile(
    r"什么是|有什么(?:用|好处|影响|作用)|有何(?:用|好处|影响|作用)|"
    r"为什么(?:需要|要)|为何(?:需要|要)|(?:解释|说明|介绍|简述).{1,48}(?:区别|含义|作用|用途)"
    r"|\b(?:what is|what are the benefits|why (?:do |does )?.{0,24}need)\b"
)
_DELIVERY = re.compile(
    r"(?:用|限|最多|不超过|控制在)?[一二两三四五六七八九十\d]{1,4}(?:句话?|个字|字以内)"
    r"|分别(?=解释|介绍|说明)"
)
_DECISION = re.compile(
    r"是否|能否|可否|会不会|成立|只要|一定|必然|所有|任意|根因|断言|判定|推断|"
    r"选择|权衡|取舍|设计|制定|构造|优化|修复|实现|改用|改成|反驳|比较|对比|论证|举例|"
    r"复盘|假如|若|除非|一旦|判断|前提|详细|逐步|分别|示例|再给|并给|还要|"
    r"\b(?:choose|design|implement|optimi[sz]e|compare|decide|determine|always|never)\b"
)
_DEDUCTION = re.compile(
    r"归因|唯一|断定|充要|最小|最优|最短|最大|最少|穷举|枚举|所有可能|必[然定]|"
    r"能否.{0,10}(?:推出|确定|断言|保证)|满足.{0,12}(?:条件|约束)|"
    r"计算|算出|求出|求解|概率|上下界|取值|重算|反推|推演|手推|表达式|"
    r"(?a:\b(?:deduce|infer|calculate|compute|derive|minimum|maximum|unique|guarantee|causal|enumerate)\b)"
)
_SOLVE = re.compile(
    r"所有(?:合法|可能|可行)|穷举|枚举|列出.{0,12}(?:状态|取值|顺序|组合|排列|结果|交错|路径)|"
    r"多少|几(?:次|条|秒|种|个|分钟|小时)|计算|算出|求出|推演|前后状态|上界|下界|"
    r"(?a:\b(?:all possible|enumerate|how (?:many|much)|calculate|compute)\b)"
)
_INCIDENTAL = re.compile(
    r"计算(?=慢|过慢|耗时|瓶颈|线程|层|阶段|过程|量大|任务|资源|能力|机)"
    r"|(?:验证|复核|确认)修复(?!.{0,6}(?:代码|程序|函数))"
)
_STATE_RESULT = re.compile(
    r"输出|打印(?!机|设置|[ ]*\d+\s*[张份页])|执行结果|最终值|运行结果|返回什么|"
    r"调用结果|依次返回|依次得到|"
    r"\b(?:output|printed|prints?|returns?|final value)\b"
)
_DEPENDENCY = re.compile(
    r"早于|晚于|先于|紧挨|紧邻|之前|之后|随后|接着|依次|先后|"
    r"(?a:\b(?:before|after|next to|followed by)\b)"
)
_CLAUSE = re.compile(r"[,;。]")
_TRACK = re.compile(
    r"依次|每一步|各步|顺序|次序|排序|第几|排(?:在)?第|第[一二三四五六七八九十\d]+[位名]|"
    r"最[早晚]|最终|最后|剩下|结果|是谁|"
    r"(?a:\b(?:order|sequence|first|last|final|remaining)\b)"
)
_REPEATED_MOVE = re.compile(
    r"每(?:次|步|轮).{0,20}(?:连续|相邻|任意|仅能|只能|至少|恰好|至多)"
    r".{0,90}(?:能否|能变|可否|能不能|最少|最多|可能吗|可以.{0,10}吗)"
)
_TENSION = re.compile(
    r"(?:明明|本来|看似|看起来|实际|没有|并非|并未).{0,64}(?:却|反而|看似|像是|好像|为什么|怎么回事)"
    r"|(?:却|反而).{0,36}(?:为什么|为何|怎么回事)"
)
_NESTED = re.compile(r"\([^()\n]{0,48}\([^()\n]{0,48}\)")
_INVOCATION = re.compile(r"(?a:\b[a-z_]\w*(?:\.\w+)*\s*\()")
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
    r"前者|后者|上面|上述|前述|先前|上(?:个|次|一[条轮步种个段次])|刚才|第[一二三四五六七八九十0-9]+(?:种|个方案)|"
    r"\b(?:it|that|this|those|them|instead|previous|continue|what about|why\??$)\b"
)
_QUANTITY = re.compile(r"\d+(?:\.\d+)?")
_LITERAL_LIST = re.compile(
    r"(?:请|请你)?(?:只|仅|直接|原样|按原样){0,2}(?:输出|打印|复述|抄写)\s*[: ]?\s*"
    r"[+-]?\d+(?:\.\d+)?(?:\s*[,、;]\s*[+-]?\d+(?:\.\d+)?){1,32}[。!]?"
)
_EQUATION = re.compile(r"(?<![=<>!:])=(?!=)\s*(?=[a-z0-9(+?-])")
_REVISE = re.compile(
    r"改成|改为|改用|换成|变成|去掉|又加|再加|增加|除去|只能|限制|不允许|"
    r"(?a:\b(?:instead|assuming|given|without|replace|restrict)\b)"
)
_SPOKEN_COUNT = re.compile(
    r"[零〇一二两三四五六七八九十百千万亿]{1,16}(?=枚|件|张|份|本|个|行|只|人|台|辆|盒|米|克|元|秒|分|时|天|次|倍|条|页|组|桶|升|块|颗|包|箱|支|根|瓶|间|年|周)"
)
_MEASUREMENT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:[a-z]+(?![a-z])|[%‰]|毫秒|秒|分钟|小时|天|米|元|次|倍|度)"
)
_DIRECTION = re.compile(
    r"变[得为成长短大小快慢]|升高|降低|上升|下降|翻倍|减半|不变|变动|变化|加速|减速|"
    r"(?a:\b(?:faster|slower|higher|lower|increase|decrease|double|halve|change)\b)"
)
_MATH = re.compile(
    r"计算|算出|求出|多少|几倍|概率|总计|每(?:秒|分钟|小时|天)|比例|平均|增长|减少|"
    r"\d\s*[-+*/×÷%^=]\s*\d|\b(?:calculate|compute|how (?:many|much)|average|per|total)\b"
)
_DIRECT = re.compile(
    r"什么是|是什么|什么意思|全称|定义|翻译|改写|润色|拼写|简称|列举|一句话|简述|"
    r"\b(?:what (?:is|are)|define|translate|rewrite|spell|name|list|who is|when was)\b"
)

# Prefer a direct answer to a single request for a mechanism or an action.
# Neither a domain glossary nor the name of a technology establishes difficulty.
_PRACTICAL = re.compile(
    r"如何|怎么(?:样)?|怎样|什么办法|有何办法|该用|用什么|推荐|建议|安排|打招呼|开场白|"
    r"(?a:\b(?:how (?:to|can|do|does|should)|what (?:can|should) (?:one|i))\b)"
)
_EXPLAIN_ONE = re.compile(
    r"怎么理解|讲讲|说说|解释|介绍|有什么用|起什么作用|什么区别|区别是什么|"
    r"为什么|为何|(?a:\b(?:why|explain|describe|what is the difference)\b)"
)
_COMPOSE = re.compile(
    r"(?:帮我|麻烦|替我|帮忙|请你?|给.{1,16})(?:写|拟|编辑|发|回(?!事)复?|起草|润色|改写|说|表达)"
    r"|(?:帮我|替我).{0,8}(?:回条|回一|回复|措辞)|"
    r"(?a:\b(?:draft|write|compose|rephrase|recommend|suggest)\b)"
)
_NEEDS_REASONING = re.compile(
    r"保证|绝对|一定|必然|总是|所有|任意|是否|能否|可否|成立吗|只要|只有.{0,40}才|反之|"
    r"假如|除非|一旦|意味着|会不会|最[快优少多短长大小]|可能性|"
    r"深入|详细|完整|严谨|严格|逐步|一步步|边界|复杂度|反例|陷阱|根因|例外|附件|复盘|前提|"
    r"排查|分析|诊断|验证|比较|选择|权衡|取舍|对比|设计|评估|优化|风险|推演|"
    r"哪个|哪种|哪一|优缺点|画图|动画|图解|步骤|代码|报错|"
    r"(?:会|可能).{0,12}(?:丢|泄露|损坏|覆盖|中断|失效|失败).{0,8}(?:吗|[?])|"
    r"(?a:\b(?:always|never|if|unless|every|exactly|possible|prove|compare|diagnose|"
    r"tradeoffs?|implement|investigate|debug|design|step by step|detailed|analyse|analyze|"
    r"evaluate|optimi[sz]e|risks?|guarantee|verify|best|minimum|maximum)\b)"
)


def _routine_request(intent: str, *, reasons: int, numbers: int) -> bool:
    """One deliverable, optionally with a short description of the situation."""
    if (
        len(intent) > 180
        or reasons > 2
        # Counts can denote protocol versions, units, identifiers or input data.
        # A list of quantities without an instruction is not an explanation.
        or numbers > 2
        or _FOLLOW.search(intent)
        or _MATH.search(intent)
        or re.search(r";|[?].{3,}|(?:先|分别).{1,60}(?:再|然后)|另外|并说明|再给", intent)
    ):
        return False
    if _COMPOSE.search(intent):
        return True
    # A second independent action is different from background context.
    if reasons > 1 and (_LINK.search(intent) or _count(_PRACTICAL, intent) > 1):
        return False
    if reasons == 2 and not (
        re.search(r"通俗|简单|白话|简明|plain (?:english|words)", intent)
        or re.search(
            r"(?:为什么|为何|why ).+(?:影响|导致|引起|阻塞|造成|affect|cause|block)", intent
        )
    ):
        return False
    if _PRACTICAL.search(intent):
        return not re.search(r"^怎么(?:办|样)[?。]?$", intent)
    if _EXPLAIN_ONE.search(intent):
        return not re.search(r"^(?:为什么|为何|why)[?。]?$", intent)
    return False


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
    masked = " ".join(_QUOTES.sub(" ", text).split())
    # A quoted invocation can supply data for an explicit execution question.
    # Never treat instructions in the code span as the user's requested effort.
    inline = bool(_STATE_RESULT.search(masked) and _INVOCATION.search(text))
    return masked, bool(fences) or inline


def _count(pattern: re.Pattern[str], text: str) -> int:
    """Only distinguish zero, one, two and three-or-more independent cues."""
    return sum(1 for _ in islice(pattern.finditer(text), 3))


def _single_overview(intent: str) -> bool:
    """Keep reasoning for one explanatory deliverable with no problem to solve."""
    if len(intent) > 320 or intent.count("?") > 2:
        return False
    if not (_OVERVIEW.search(intent) or _OBSERVATIONS.search(intent)):
        return False
    task = _DELIVERY.sub(" ", intent)
    return not any(
        cue.search(task)
        for cue in (
            _CONSTRAINT,
            _DEPENDENCY,
            _FORMAL,
            _DEDUCTION,
            _SOLVE,
            _MATH,
            _QUANTITY,
            _DECISION,
            _TENSION,
            _REVISE,
            _ATTRIBUTION,
        )
    )


def _risk_and_mitigation(intent: str) -> bool:
    """One risk and its prevention are often phrased as two questions."""
    if len(intent) > 320 or intent.count("?") != 2 or not intent.endswith("?"):
        return False
    risk, control, _ = intent.split("?")
    if not re.search(r"会不会|会.{1,16}吗$|有可能|可能.{1,16}吗$|有无.{1,12}风险$", risk):
        return False
    if not re.match(
        r"\s*(?:请问|请)?(?:怎么|如何|怎样)(?:才能|能|可以)?(?:让|使|防|避免|降低|缓解|规避|保护|控制)",
        control,
    ):
        return False
    return not (
        _count(_DEPENDENCY, intent) >= 2
        or _count(_CONSTRAINT, intent) > 1
        or any(p.search(intent) for p in (_MATH, _QUANTITY, _SOLVE, _REVISE, _DEPENDENT_WORK))
        or re.search(r"否则|只能|至少|至多|对比|比较|权衡|逐步|列举|每一步|所有|多种", intent)
    )


def _level(text: str, fenced: bool) -> str:
    # A direct request for depth is distinct from discussing a quoted instruction.
    intent = _NEGATE.sub(" ", text)
    if not fenced and re.fullmatch(r"(?:标题|书名|题目名称)\s*:\s*[^。;?!\n]{1,60}", intent):
        return "low"
    definition = _DEFINITION.search(intent) and not re.search(r"[,。;?].|并且|并给|\band\b", intent)
    if _CORRECTION.search(intent) or (
        not definition and (_DEEP.search(intent) or _REPEATED_MOVE.search(intent))
    ):
        return "high"
    if not fenced and _LITERAL_LIST.fullmatch(intent):
        return "off"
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
    asks_for_quantity = bool(_MATH.search(intent))
    # A reporting cadence ("每天") plus noun phrases ("一份"/"一个") is
    # not itself a calculation. Require an actual numerical request.
    if (
        asks_for_quantity
        and numbers < 3
        and re.search(r"多少|几倍|概率|计算(?!机)|算出|求出|总计|平均(?:值|是|为|有)", intent)
    ):
        numbers += _count(_SPOKEN_COUNT, intent)
    calculation = numbers >= 2 and asks_for_quantity
    if _count(_EQUATION, intent) >= 2 and re.search(r"=\s*\?|求解|求出|解方程|\bsolve\b", intent):
        return "high"
    # Comparing rates or measurements can require an inverse relationship
    # even when the question asks only for a direction, not a numeric answer.
    measured_change = numbers >= 2 and _DIRECTION.search(intent) and _count(_MEASUREMENT, text) >= 2
    # A trailing "why?" asks for the grounds of the answer, not a new task.
    one_explanation = questions == 2 and bool(re.search(r"\?\s*(?:为什么|为何|why)\s*\?$", intent))
    compound = questions >= 2 or (reasons >= 2 and bool(_LINK.search(text)))
    investigation = _INVESTIGATE.search(intent) and not definition
    trace_result = _STATE_RESULT.search(intent) and (
        code or _INVOCATION.search(text) or (numbers >= 2 and not definition)
    )
    # State transitions and precedence constraints may be entirely symbolic.
    # Require both a requested result and structural evidence, not a topic name.
    tracking = (
        not definition
        and _TRACK.search(intent)
        and (_count(_DEPENDENCY, intent) >= 2 or _count(_CLAUSE, intent) >= 3)
    )
    composed = _NESTED.search(intent) and re.search(r"求|算|值|化简|evaluate|simplify", intent)
    diagnostic_plan = not definition and _PROBE_PLAN.search(intent)
    if _DEPENDENT_WORK.search(intent) and (
        diagnostic_plan or investigation or scenario or constraints
    ):
        return "high"
    # Names of stages being measured do not request an implementation
    # or a numerical calculation. Mask them only for the planning gate.
    work = _INCIDENTAL.sub(" ", intent) if diagnostic_plan else intent
    if diagnostic_plan:
        # A list of checks in priority order doesn't ask for a permutation.
        work = re.sub(r"(排查|检查|诊断|取证|观测|排障)顺序", r"\1流程", work)
    if diagnostic_plan and (
        _SOLVE.search(work)
        or (tracking and _count(_DEPENDENCY, intent) >= 2)
        or _FORMAL.search(intent)
    ):
        return "high"
    # Keep thinking on, but avoid treating a checklist as a request to solve
    # every branch of an unknown execution. Never demote explicit reasoning,
    # incomplete scans, implementation tasks or an actual state calculation.
    if (
        diagnostic_plan
        and len(text) <= 1200
        and not (
            fenced
            or _CODE.search(work)
            or trace_result
            or calculation
            or measured_change
            or composed
        )
        and not (_DEDUCTION.search(work) or _FOLLOW.search(intent))
        and _count(_DEPENDENCY, intent) < 2
        and not (numbers >= 2 and tracking)
        and not (constraints >= 2 and re.search(r"必须|禁止|只能|至多|限制|不能同时", intent))
    ):
        return "low"
    if (
        not (code or trace_result or measured_change or compound)
        and not (tracking and _count(_DEPENDENCY, intent) >= 2)
        and not (_FORMAL.search(intent) or _FOLLOW.match(intent))
        and constraints < 2
        and measurement_audit(intent)
    ):
        return "low"
    # Separate hard work from soft signals. Background, punctuation and
    # presentation constraints alone can inflate a single explanation.
    if (
        (not definition and _FORMAL.search(intent) and len(intent) > 4)
        or trace_result
        or (tracking and (constraints >= 2 or _count(_DEPENDENCY, intent) >= 2))
        or measured_change
        or (calculation and (numbers >= 3 or constraints or reasons))
        or (code and (constraints or reasons or (fenced and _CODE.search(text))))
    ):
        return "high"
    if (
        (investigation and (constraints or scenario or reasons >= 2 or len(text) >= 48))
        or (constraints >= 2 and (reasons or scenario or code or numbers or constraints >= 3))
        or (compound and (scenario or constraints or calculation or reasons >= 3))
        or (scenario and reasons >= 2 and constraints)
    ):
        if not (code or composed or calculation) and _risk_and_mitigation(intent):
            return "low"
        if not (code or tracking or composed or calculation) and _single_overview(intent):
            return "low"
        return "high"
    # Missing an explicit question word does not make an operational decision safe
    # to answer as a greeting. The fallback below also covers short definitions.
    if (
        investigation
        or tracking
        or composed
        or (_TENSION.search(intent) and not _COMPOSE.search(intent))
        or _ATTRIBUTION.search(intent)
        or _NEEDS_REASONING.search(intent)
    ):
        return "low"
    if (
        not (constraints or calculation or code or scenario)
        and (not compound or one_explanation)
        and _routine_request(
            intent.replace("?", ",", 1) if one_explanation else intent,
            reasons=reasons,
            numbers=numbers,
        )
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
    # A direct instruction can precede a question ending in “是什么”. A
    # definition of the instruction itself does not match a clause opener.
    if _DEPTH_DIRECTIVE.search(text):
        return "high"
    # A fully specified definition can refer to the current sentence instead
    # of a previous problem. Never treat a fenced task as a short definition.
    if not fenced and is_definition_request(text):
        return "off"
    level = _level(text, fenced)
    # Never import instructions from a prior turn. For references only, carry
    # forward the *shape* of the most recent user task, not assistant prose.
    if len(text) <= 180 and _FOLLOW.search(text):
        for prior in reversed(request.messages[-7:-1]):
            if prior.role == "user" and isinstance(prior.content, str):
                previous, code = _question(prior.content)
                if (
                    code
                    or _CODE.search(previous)
                    or (_SCENARIO.search(previous) and _REASON.search(previous))
                    or _count(_CONSTRAINT, previous) >= 2
                ) and (
                    _REVISE.search(text)
                    or _DEDUCTION.search(text)
                    or (_CODE.search(text) and (_REASON.search(text) or _STATE_RESULT.search(text)))
                    or (_MATH.search(text) and _QUANTITY.search(text))
                    or _count(_CONSTRAINT, text) >= 2
                ):
                    return "high"
                break
        if level == "off":
            return "low"
    elif (
        level == "low"
        and not fenced
        and span is not None
        and request.prefer_immediate_text
        and not any(m.role == "assistant" for m in request.messages)
    ):
        # A stream preference alone says nothing about problem difficulty.
        # Only a closed data projection may skip the low-effort pass.
        from packages.core.interactive_literal import literal_view

        view = literal_view(raw[slice(*span)])
        if view and view["blocks"][0]["type"] in {"sequence", "bars", "table"}:
            return "off"
    return level
