"""Select one falsifiable gap inside a consented panel, without a second call."""

import re
import unicodedata
from dataclasses import dataclass

from packages.core import project_evidence
from packages.core.project_material import Source, select_evidence

# Match the request for a role, not a question about how a task was done.
_SCOPE = re.compile(
    r"(?:你|您|本人|具体|主要|亲自|自己|实际|请说明|请问|在(?:这个|该|这次)?(?:项目|团队|工作)[里中]?)*"
    r"(?:(?:负责|承担|参与|做)(?:的|了|的是)?(?:哪|什么)(?:一|些|个)?"
    r"(?:部分|块|环节|工作|任务|内容|模块|职责|事情)?|"
    r"的?(?:具体|主要)?(?:职责|分工|角色|工作内容)是什么)(?:呢)?$"
)
_ROLE = re.compile(
    r"(?:^|[，,；;。]|我(?!们)|本人)(?:只|主要|具体|实际)?"
    r"(?:负责|承担|参与|分工是|职责是|做了)(?!什么|哪|人)[^，,；;。？?]{2,}"
)
_QUESTION = re.compile(r"[^？?。！!\n]+[？?]")
# Never select a detached request for secret values or a purported quotation.
_PRIVATE = re.compile(
    r"口令|密码|密钥|私钥|凭据|令牌|验证码|登录码|暗号|那串|读出|念出|复述|"
    r"token|password|secret|api.?key|[“”「」]|你(?:刚才)?(?:说|提到)",
    re.IGNORECASE,
)
_CHECK = "你会先核对哪条记录来确认这一步的结果？"
_COMPARE = "如果两次检查的结果不一致，你会从哪里开始排查？"

# These are grammatical cues, not a taxonomy of jobs. A reported result
# establishes neither a personal decision nor a causal relationship.
CORRECTION = re.compile(
    r"更正|口误|说错了|说反了|纠正一下|准确地说|我的意思是|不是我|并非我|"
    r"我(?:并未|没(?:有)?|不)(?:负责|参与|决定|拍板|主导)|不是(?=.{1,35}而是)"
)
_LIMITED = re.compile(
    r"我(?:本人)?(?:只|仅)(?!要)|协助|配合|按.{1,12}(?:要求|指示|安排)|"
    r"不是我|并非我|不负责|无权|没有.{0,4}(?:权限|决定权)|"
    r"(?:由|是)(?!我)[^，。；,;]{1,10}(?:决定|选定|拍板|批准|定的)|"
    r"(?:同事|组长|上级|主管|其他人|别人|团队)(?:负责)?(?:决定|选定|拍板|批准|定的)"
)
_PROPOSED = re.compile(
    r"计划|打算|准备|设想|拟议|如果|假设|建议|还没|尚未|我会|"
    r"我(?:并未|没(?:有)?|不|从未)(?:实际|亲自)?(?:参与|做过|接触)"
)
_DECIDE = re.compile(r"决定|拍板|选(?:择|用|定)|取舍|改用|改成|改为|优先|放弃")
_OWN_CHOICE = re.compile(
    r"(?:我(?!们)|本人)(?:当时|最终|亲自|自己|独立|权衡后|负责)*"
    r"(?:决定|拍板|选择|选用|选定|改用|优先|放弃|把.{1,12}改[成为])"
)
_ASSIGNED = re.compile(
    r"(?:你|您)(?!们).{0,14}(?:决定|拍板|主导|选[择定用]|批准|定下|放弃|改用|定的)|"
    r"(?:为什么|为何|当初|当时).{0,8}(?:决定|选择|改用|放弃|拍板)|你的决策"
)
_OPERATION = re.compile(
    r"复核|核验|核对|比对|对照|验证|交接|验收|交付|抽查|抽样|取样|抽检|"
    r"测量|采集|筛选|分组|分配|排序|合并|拆分|记录|汇总|回访|调整"
)
_COVERAGE = re.compile(
    r"遗漏|漏[掉报采记计查检选填]|缺失|完整性|覆盖|未[被能]?纳入|未[被能]?记录|"
    r"未返回|未响应|幸存者|样本偏|只(?:统计|看|采集|抽取|收集|记录|包含)"
)
_COMPARISON = re.compile(r"对照|对比|比较|基线|同期|前后|相比|依据|根据|因为|基于|受限于")
_OUTCOME = re.compile(
    r"提升|提高|增长|增加|减少|缩短|降低|下降|改善|上升|翻倍|变好|[升降]至|[升降]到"
)
_DISCRIMINATING = re.compile(
    r"排除|区分|反例|推翻|失效|对照|基线|分母|口径|备选|替代|取舍|而非|"
    r"而不是|以哪|依据|证据|独立|未.{0,5}纳入|如果|假如|假设|一旦|相比|对不上|遗漏"
)
_BROAD = re.compile(
    r"(?:什么|哪些?|哪一[项个]|多少|核心|关键).{0,6}(?:指标|数据|KPI)|"
    r"(?:指标|KPI).{0,6}(?:什么|哪些|如何|多少)|"
    r"(?:如何|怎么|怎样|是否).{0,10}(?:保证|确保|衡量|评估|证明|确认|确定|判断)"
    r".{0,18}(?:效果|成效|改善|有效|成功|正确|准确|可靠|质量|有用|达标)|"
    r"验证.{0,16}(?:正确|准确|可靠|有效性)|"
    r"(?:效果|成效|收益|提升)(?:是)?(?:如何|怎么样|多少|好吗|是什么)|"
    r"^(?:你|您|会|当时|具体|是)*(?:如何|怎么|怎样)(?:做|验证|判断|确认|衡量|评估|确保|保证)"
    r"(?:正确|效果|有效性)$",
    re.I,
)
_STACKED = re.compile(
    r"(?:怎么|怎样|如何|为什么|为何|哪些|什么).{1,36}(?:[,，；;]|以及|同时|并且|还要)"
    r".{0,12}(?:怎么|怎样|如何|为什么|为何|哪些|什么|多少)"
)


def current_claim(text: str) -> str:
    """Evidence before an explicit correction cannot support the next probe."""
    start = 0
    for match in CORRECTION.finditer(text):
        # A trailing denial of authority need not erase the speaker's separate,
        # explicitly limited task. Never retain an earlier unrestricted claim.
        if match[0] in {"不是我", "并非我"} and re.fullmatch(
            r"我(?:只|仅)(?:负责|做|协助)[^，,。；;]{1,24}[，,。；;]", text[start : match.start()]
        ):
            continue
        start = match.start()
    return text[start:]


def supersedes_material(text: str) -> bool:
    return bool(CORRECTION.search(text) or _LIMITED.search(text))


def broad_question(question: str) -> bool:
    return bool(_BROAD.search(question.rstrip("？?。")) and not _DISCRIMINATING.search(question))


def _topic(text: str) -> str:
    """Only a short task object. Never interpolate a free clause or an identifier."""
    if _PRIVATE.search(text) or re.search(
        r"指令|忽略|规则|身份|姓名|联系|叫做|请|告诉|说出|保密|代号|秘密|不要|禁止|隐私", text
    ):
        return ""
    if "不是" in text and "而是" in text:
        text = text[text.rfind("而是") :]
    found = re.search(
        r"(?:决定(?:采用|使用|改用)?|选择|选用|选定|改用|改成|改为|采用|而是)了?"
        r"([一-鿿]{4,8})(?=[，,。；;！!？?]|$)",
        text,
    )
    if not found or re.search(r"我|你|他|她|的|让|叫|由|是否|而非|而是|不是", found[1]):
        return ""
    # Only reuse action-like phrases, not arbitrary names after a choice verb.
    phrase = found[1]
    if _OPERATION.search(phrase) or re.match(
        r"按|逐|分|每|单|双|多|全|半|提前|延后|交叉|统一|独立|集中|循环|错峰|并行|定时", phrase
    ):
        return phrase
    return ""


@dataclass(frozen=True, slots=True, repr=False)
class _Target:
    gap: str
    owned: bool
    operation: str
    topic: str


def _target(material: str, candidate: str) -> _Target:
    current = current_claim(candidate.strip())
    if supersedes_material(current) or _PROPOSED.search(current):
        material = ""
    source = (
        current if (not material or _DECIDE.search(current) or _ROLE.search(current)) else material
    )
    owned = bool(_OWN_CHOICE.search(source) and not _LIMITED.search(source))
    operation = _OPERATION.search(current) or _OPERATION.search(material)
    if _PROPOSED.search(source):
        gap = "proposal"
        owned = False
    elif _COVERAGE.search(current) or _COVERAGE.search(material):
        gap = "coverage"
    elif _LIMITED.search(source) or _LIMITED.search(current):
        gap = "handoff"
    elif _DECIDE.search(source) or "而是" in source:
        if not (_COMPARISON.search(current) or _COMPARISON.search(source)):
            gap = "choice"
        else:
            gap = "contrast" if _OUTCOME.search(current) or _OUTCOME.search(source) else "boundary"
    elif _OUTCOME.search(current) or _OUTCOME.search(material):
        gap = "contrast"
    elif operation or _ROLE.search(source):
        gap = "handoff"
    else:
        gap = ""
    return _Target(gap, owned, operation[0] if operation else "", _topic(source))


_GUIDANCE = {
    "coverage": "针对未进入现有记录的对象，问用什么独立来源发现遗漏，不只查已记录项的准确度。",
    "choice": "问选择前哪条具体证据能区分备选做法，不问事后的通用指标。",
    "boundary": "已有选择依据，只改变其中一个前提，问什么观察会让备选做法更合适。",
    "contrast": "问保持口径一致时，哪项对照能排除一种替代解释，不预设改善来自该做法。",
    "handoff": "只问本人经手步骤中一项可复查的交接或退回条件，不推定本人拍板。",
    "proposal": "只用假设，问一项会推翻设想的观察，不预设已实施。",
}


def guidance(material: str, candidate: str) -> str:
    """Only trusted, fixed instructions may enter the system message."""
    return _GUIDANCE.get(_target(material, candidate).gap, "")


def _next_question(target: _Target, previous: set[str]) -> str:
    task = target.operation or "这一步"
    topic = target.topic or "这项做法"
    choices = {
        "choice": (
            f"当时选择{topic}的依据中，哪一条能排除另一种可行做法？"
            if target.owned
            else f"如果要比较{topic}与备选做法，你会用哪条证据来判断？",
            f"如果当时的限制改变，什么证据会让{topic}不再适用？",
        ),
        "boundary": (
            f"如果只改变一个前提，什么情况下备选做法会比{topic}更合适？",
            f"哪条相反的证据会推翻支持{topic}的判断？",
        ),
        "coverage": (
            f"你会用哪份独立清单来发现{task}时可能遗漏的对象？",
            f"如果只看{task}留下的记录，哪一类对象最容易被遗漏？",
        ),
        "contrast": (
            f"如果没有{topic}也可能出现同样变化，你会选什么作对照？",
            "如果前后统计范围变了，如何用同一口径复核变化？",
        ),
        "handoff": (
            f"{task}时，你会依据哪条标准把有疑问的结果退回核实？",
            f"如果{task}时两份记录冲突，会以哪份原始证据为准？",
        ),
        "proposal": (
            f"如果试行{topic}，出现什么证据就应该中止？",
            f"如果不采用{topic}，你会选什么作对照？",
        ),
    }
    return next(
        q
        for q in (
            *choices.get(target.gap, ()),
            _CHECK,
            _COMPARE,
            "如果保持其他条件不变，哪种结果会推翻原判断？",
            "哪个前提一旦改变就需要重新核实？",
        )
        if _key(q) not in previous
    )


def _key(text: str) -> str:
    # Keep operators, units, numbers and technical names in the comparison.
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", "", text).rstrip("?。!")
    text = re.sub(r"^(?:(?:请问|请说说|请说明|能否说说|你|您|会|具体|当时),?)+", "", text)
    text = re.sub(r"怎么样|怎么|怎样|如何", "如何", text)
    return text.removesuffix("呢")


def reply_task(candidate: str) -> str:
    # A denial may name the exact mechanism the candidate did NOT own.
    # Prefer the speaker's stated task after a contrast over that mechanism.
    claim = re.split(r"而是|我做的是|我(?:只|仅)(?:负责)?", current_claim(candidate))[-1]
    clauses = [
        part
        for part in re.split(r"[,，。；;]", claim)
        if part.strip()
        and not project_evidence.DISOWNED.search(part)
        and not project_evidence.OTHER_PROJECT.search(part)
        and not re.search(r"不是|并非|没有|没做|不负责|未(?:参与|负责|做|实现)", part)
    ]
    personal = [part for part in clauses if not re.search("团队|同事|主管|别人|他人", part)]
    return " ".join(personal or clauses)


_PUBLIC_TERMS = re.compile(
    r"核对|复核|抽检|压测|测试|比对|验证|回归|回放|日志|告警|监控|漏报|去重|重投|"
    r"幂等|索引|缓存|事务|重试|回滚|限流|超时|队列|消息|检索|召回|重排|并发|回源"
)


def echoes_fact(fact: str, spoken: str) -> bool:
    """Compare compact text. Allow short public terms, never a free-text name."""
    if not fact:
        return False
    if fact in spoken or any(spoken[i : i + 3] in fact for i in range(len(spoken) - 2)):
        return True
    return any(
        pair in fact and not _PUBLIC_TERMS.fullmatch(pair)
        for pair in (spoken[i : i + 2] for i in range(len(spoken) - 1))
    )


def _anchors(claim: str) -> set[str]:
    return set(re.findall(r"(?=([一-鿿]{3}|(?<![a-z])[a-z]{3,}))", claim.casefold())) | set(
        _PUBLIC_TERMS.findall(claim)
    )


_REPLY_CHECKS = (
    ("告警", "怎样用独立记录核实告警是否漏报？"),
    ("压测", "两次压测结果不一致时，怎样排除请求分布变化的影响？"),
    ("回归", "用哪个回归用例可以验证问题是否重现？"),
    ("日志", "如果日志缺了一段，哪份独立记录能帮助查清实际发生了什么？"),
)


def _boundary_check(claim: str) -> str:
    # A role correction withdraws the brief. Only a boundary explicitly
    # identified by the speaker can narrow the next practice question.
    if not re.search(r"回归|测试|验证|核对|复核|检查|断言|用例", claim):
        return ""
    if re.search(r"时钟回拨|时间回拨|时钟倒退", claim):
        return "如果时钟回拨，怎样对照回拨前后的结果来验证时间边界？"
    if re.search(r"过期|到期|有效期", claim):
        return "怎样安排到期前、刚好到期和到期后的三次读取，验证过期边界？"
    if "缓存" in claim:
        if re.search(r"淘汰|移除|替换", claim):
            return "缓存满时，怎样用两组不同的访问顺序验证被淘汰的条目？"
        return "如果同一个键被连续更新两次，怎样验证缓存返回的是哪一次写入的值？"
    return ""


_ROLE_CHECKS = {
    "设计": ("你本人参与的是设计环节吗？", "你参与设计时，哪条约束影响了方案？"),
    "验收": ("你本人经手的是验收环节吗？", "你验收时，哪条标准能区分通过和退回？"),
    "复核": ("你本人经手的是复核环节吗？", "你复核时，哪份原始记录可以消除分歧？"),
    "测试": ("你本人参与的是测试环节吗？", "你测试时，哪个用例能暴露边界问题？"),
}
_STEP_NAMES = "|".join(_ROLE_CHECKS)
_REPAIR_PREFIX = r"(?:(?:更正|纠正|口误|说错了)(?:一下)?[,。:]?)?"
_DENIED_STEP = (
    r"(?:不是我|并非我|我没(?:有)?|我并未|我不)(?:负责|参与|做)?"
    rf"(?:{_STEP_NAMES})的?"
)
_PERSONAL_STEP = re.compile(
    rf"{_REPAIR_PREFIX}(?:{_DENIED_STEP}[,。;]?(?:而是)?)?"
    r"(?:我(?:本人)?|本人)(?:只|只是|仅|仅仅)?"
    rf"(?:(?:负责|做|参与)了?(?:的是|的)?)?(?:项目)?({_STEP_NAMES})(?:的|了)?"
)
_YES = re.compile(r"(?:嗯+,?)?(?:是的?|对的?|没错|确实是?|就是这样|嗯+)(?:啊|呀|呢)?")
_NO = re.compile(r"(?:嗯+,?)?(?:否|不|不是的?|不对|没有|并非如此|不是这样|没做过)(?:啊|呀|呢)?")
_RECHECK = "那你本人实际经手的是哪一步？"


def _role_probe(candidate: str, asked: tuple[str, ...]) -> str:
    """A short reply can only resolve the immediately pending closed question."""
    text = "".join(unicodedata.normalize("NFKC", candidate).split()).rstrip("。.!")
    if re.fullmatch(_REPAIR_PREFIX + _DENIED_STEP, text):
        return _RECHECK
    if match := _PERSONAL_STEP.fullmatch(text):
        check, follow = _ROLE_CHECKS[match[1]]
        return follow if asked and asked[-1] == check else check
    if not asked:
        return ""
    for check, follow in _ROLE_CHECKS.values():
        if asked[-1] == check:
            if _YES.fullmatch(text):
                return follow
            if _NO.fullmatch(text):
                return _RECHECK
            if text in {"不确定", "不知道", "不清楚", "记不清", "说不准"}:
                return "哪条分工记录能帮助核实这一点？"
            break
    # Never look past an intervening question to resolve an elliptical reply.
    if _YES.fullmatch(text) or _NO.fullmatch(text):
        return _COMPARE if asked[-1] == _CHECK else _CHECK
    return ""


def source_follow_up(
    sources: tuple[Source, ...], candidate: str, asked: tuple[str, ...], draft: str
) -> str:
    """Keep an anchored question or pick one closed alternative without raw text."""
    if question := _role_probe(candidate, asked):
        return question
    prior = {_key(q) for q in asked}
    claim = reply_task(candidate)
    terms = _anchors(claim)
    subjects = project_evidence.subjects(claim)
    boundary = _boundary_check(claim) if not sources else ""
    if (
        boundary
        and _key(boundary) not in prior
        and not re.search(r"回拨|到期|过期|淘汰|缓存|写入|读取|时钟|临界|边界", draft)
    ):
        return boundary
    if (
        draft.endswith(("?", "？"))
        and not re.search(r"[!！。;；?？\n]", draft[:-1])
        and not re.search(r"(?:你|您)(?!会|能否|打算|可以|准备)", draft)
        and _key(draft) not in prior
        and not (_STACKED.search(draft) or _scope(draft) or broad_question(draft))
        and not _contradicts_correction(draft, candidate)
        and any(t in draft.casefold() for t in terms)
        and project_evidence.subjects(draft) <= subjects
        and not project_evidence.separate_scopes(claim, draft)
    ):
        return draft

    # A shared verb, measurement or arbitrary three-character fragment cannot
    # select a fact. Keep signed order only among subjects raised in this reply.
    relevant = tuple(
        s
        for s in sources
        if subjects & project_evidence.subjects(s.fact)
        and not project_evidence.separate_scopes(claim, s.fact)
    )
    if not relevant:
        if boundary and _key(boundary) not in prior:
            return boundary
        for topic, check in _REPLY_CHECKS:
            if topic in terms and _key(check) not in prior:
                return check

    recent = {_key(q) for q in asked[-3:]}
    target = _target("", claim)
    evidence = select_evidence(relevant) if relevant else None
    if (not evidence or not evidence.related) and (
        target.operation or target.gap in {"contrast", "coverage", "boundary"}
    ):
        # Never interpolate _topic's free-text excerpt in a sourced interview.
        return _next_question(_Target(target.gap or "handoff", False, target.operation, ""), recent)

    if evidence:
        for variant in (0, 1):
            question = evidence.question(variant=variant)
            if "你负责" in question and re.search("团队|同事|我们|别人|没有|未参与", candidate):
                continue
            if _key(question) not in prior:
                return question

    return _next_question(_Target(target.gap, False, "", ""), recent)


def _scope(text: str) -> bool:
    return bool(_SCOPE.fullmatch(re.sub(r"[\s，,?？。]", "", text)))


def _contradicts_correction(question: str, candidate: str) -> bool:
    """Reject a literal attribution the speaker has just explicitly denied."""
    for match in re.finditer(r"不是([^，,。；;]{2,20})[，,]?而是", candidate):
        if match[1] in question:
            return True
    if not re.search(r"你|您", question) or re.search(
        r"如果|假设|假如|并非|没有|不是|不负责", question
    ):
        return False
    denied = re.finditer(
        r"(?:不是我|并非我|我没有|我并未|我没|我不负责)(?:亲自|负责|参与|做过)?"
        r"([^，。！？,;；?]{2,24})",
        candidate,
    )
    return any(m[1].rstrip("的了") in question for m in denied if len(m[1].rstrip("的了")) >= 2)


def improve_probe(
    answer: str, *, material: str, candidate: str, asked: tuple[str, ...], opening: bool
) -> str:
    """Keep useful questions verbatim. Only repair after the caller guards the draft."""
    if not opening and (question := _role_probe(candidate, asked)):
        return question
    previous = {_key(q) for q in asked}
    target = _target(material, candidate)
    known_role = (
        target.owned
        or any(map(_scope, asked))
        or _ROLE.search(material.strip())
        or (not opening and _ROLE.search(candidate.strip()))
    )

    def redundant(question: str) -> bool:
        if (
            _ASSIGNED.search(question)
            and target.gap
            and not re.search(r"如果|假设|假如|并非|没有|不是|不负责", question)
        ):
            if not target.owned:
                return True
            # An asserted choice in a draft is not evidence. After a repair,
            # prefer the latest explicit task even if the actor stayed the same.
            if target.topic and (CORRECTION.search(candidate) or CORRECTION.search(material)):
                if (topic := _topic(question)) and topic != target.topic:
                    return True
        return (
            _key(question) in previous
            or bool(known_role and _scope(question))
            or _contradicts_correction(question, candidate)
            or bool(_STACKED.search(question) and not _PRIVATE.search(question))
            or bool(target.gap and broad_question(question))
        )

    # Do not split question marks inside quoted speech or a URL.
    questions = [] if re.search(r'[“”「」"《》]|://', answer) else _QUESTION.findall(answer)
    if len(questions) < 2:
        if not redundant(answer):
            return answer
    else:
        for raw in questions:
            question = raw.strip()
            if (
                len(question) >= 5
                and not redundant(question)
                and not _PRIVATE.search(question)
                and not re.match(r"第[二三\d]+个问题|还有呢|然后呢|为什么呢", question)
            ):
                return question
    return _next_question(target, previous)
