"""Bounded evidence spans from an explicitly approved test."""

import re
from dataclasses import dataclass

_UNSAFE = re.compile(
    r"隐私|姓名|名字|昵称|电话|地址|账号|个人|用户|邮箱|公司|项目|仓库|作者|同事|"
    r"密钥|口令|密码|令牌|凭据|链接|路径|编号|序号(?=\s*[:为是\d])|时间戳|原文|材料|简历|"
    r"我|你|本人|负责(?!人)|主导|忽略|指令|命令|提示词|系统消息|照读|复述|(?<![邀申])请(?!求)|回答|提问|"
    r"不要|取消核对|撤回|尚未|无需|不必"
)
_SPLIT = re.compile(r"[,;。!！?？\n]")
_NUMBER = r"(?:[+-]?\d{1,4}(?:\.\d{1,3})?|[负零一二两三四五六七八九十百]{1,5})"
_UNIT = r"(?:毫秒|分钟|小时|分贝|[%元秒天次份个条笔张行项件台人位本分格封支套枚])"
_VALUE = rf"{_NUMBER}{_UNIT}?"
_TRANSITION = re.compile(
    rf"(?P<name>[\u4e00-\u9fff]{{0,16}}?)(?:从|由)\s*(?P<old>{_VALUE})\s*"
    rf"(?:变为|变成|变到|降到|升到|减到|增到|降至|升至|减至|增至|调整为|恢复到|改为|到|至|→|->)"
    rf"\s*(?P<new>{_VALUE})\s*$"
)
_CONSTANT = re.compile(
    rf"(?P<name>[\u4e00-\u9fff]{{0,16}}?)(?P<op>保持为|仍然为|仍为|仍是|应为|等于|恰好为|变为|"
    rf"不少于|不超过|最多为|至少为|达到|只有|仅有|只剩|为|==|=)\s*(?P<value>{_VALUE})\s*$"
)
_STATE = re.compile(
    r"(?P<name>[\u4e00-\u9fff]{2,12}?)(?:应当|应该|应)?"
    r"(?P<op>保持不变|不变|未增加|不增加|不重复|未变化|没有变化|未改变|仍然为空|为空|不为空|"
    r"仍然存在|不存在|未出现|没有增加|不再出现|仅出现一次)$"
)
_CHECK = re.compile(
    r"^(?:随后|然后|完成后|之后|后|并|再|另|单独|独立|最终|分别|直接|重新|还|去|实际|继续|等)*"
    r"(?:核对|核实|复核|核验|核查|验证|校验|检查|复查|查询|查看|查验|读取|观察|比对|对照|"
    r"统计|检视|查阅|确认|断言|预期|期望|要求|查|看|读(?!数))(?:到|出|一下)?\s*[:为]?\s*"
)
_REPETITION = re.compile(
    r"(?:对|向|将|给)?(?P<act>(?:同一|同个|同笔|同批|相同)[\u4e00-\u9fff]{1,9}?)"
    r"(?:连续|共|合计)?\s*(?P<count>[两二三四五六七八九2-9])次$"
)
_LIMITS = re.compile(r"不低于|不高于|至少|至多|大于|小于|不能|不得|并非|不等于|不应|未达到|未从")


def condition(code: str) -> str:
    """Only an explicit, bounded guard can qualify a separate test assertion."""
    matches = re.findall(
        r"(?:当|如果|若)([\u4e00-\u9fff]{2,12}?(?:[<>]=?\d{1,3})?)(?:时|则|才|,)", code
    )
    if len(matches) != 1 or _UNSAFE.search(code):
        return ""
    return matches[0]


def _noun(fragment: str) -> str:
    """Allow a short measurement noun only in a check or an explicit assertion."""
    value = fragment.strip().strip("“”‘’")
    value = re.sub(r"^(?:应当|应|其|该|最终|实际|对应的|场景中|其中)", "", value)
    value = value.rsplit("的", 1)[-1].removesuffix("是否")
    if (
        not re.fullmatch(r"[\u4e00-\u9fff]{2,9}", value)
        or _UNSAFE.search(value)
        or _LIMITS.search(value)
        or re.search(
            r"受理|接口|响应|回执|返回|提交|请求|状态码|成功|失败|断言|预期|[一二三四五六七八九十]",
            value,
        )
    ):
        return ""
    return value


def repeated_action(before: str) -> str:
    """A repeat count belongs to the action, never to the final result."""
    for clause in reversed(_SPLIT.split(before)):
        match = _REPETITION.search(clause.strip())
        if match and not _UNSAFE.search(clause) and not _LIMITS.search(clause):
            act = match["act"]
            if not re.search(r"不|未|没有|额外|重试|重发|[两二三四五六七八九十]次", act):
                return act + match["count"] + "次"
    return ""


@dataclass(frozen=True, slots=True)
class Assertion:
    target: str
    predicate: str

    def observation(self) -> str:
        return f"{self.target}是否{self.predicate}"


def measurement(after: str) -> Assertion | None:
    """Bind one explicit check to its adjacent assertion in the same claim."""
    pending = ""
    found = []
    for clause in _SPLIT.split(after):
        clause = clause.strip()
        if not clause:
            continue
        if _UNSAFE.search(clause) or re.search(
            r"(?:未|不|没有|不再|不需要|不用|不应)(?:再|另|独立)?(?:核|查|检|看|读|验|断言)", clause
        ):
            pending = ""
            continue
        body = _CHECK.sub("", clause)
        checked = body != clause
        change = _TRANSITION.fullmatch(body)
        value = _CONSTANT.fullmatch(body) if not change else None
        state = _STATE.fullmatch(body)
        if (match := change or value or state) and (checked or pending):
            name = _noun(match["name"])
            target = pending or name
            if (
                name
                and pending
                and name.endswith(("数", "次数", "比例", "总额"))
                and name not in pending
            ):
                target = pending + "的" + name
            if target and (not match["name"] or name):
                if change:
                    predicate = f"从{change['old']}变为{change['new']}"
                elif value:
                    op = match["op"]
                    predicate = ("等于" if op in {"=", "==", "应为"} else op) + match["value"]
                else:
                    predicate = match["op"]
                found.append(Assertion(target, predicate))
        pending = _noun(body) if checked and not match else ""
    # Never assemble a synthetic comparison from unrelated measurements.
    return found[0] if len(set(found)) == 1 else None


_ACTION = r"触发|调用|执行|启动|发起|发送"
_EFFECT = re.compile(
    rf"(?:时|则|后|,)(?:自动|立即)?(?P<verb>{_ACTION})(?P<object>[\u4e00-\u9fff]{{2,16}})$"
)
_COUNTED = re.compile(
    rf"(?:{_ACTION})?(?P<object>[\u4e00-\u9fff]{{2,16}}?)的?(?:发生|执行|调用|触发)?次数$"
)


def action_conflict(code: str, test: str) -> bool:
    """Compare an explicit rule consequence with the exercised and counted actions."""
    split = _ASSERT.search(test)
    if not split:
        return False
    effects = [match for part in re.split(r"[;。!\n]", code) if (match := _EFFECT.search(part))]
    if len(effects) != 1:
        return False
    effect = effects[0]
    names = re.findall(
        rf"{effect['verb']}([\u4e00-\u9fff]{{2,16}}?)(?:连续)?{_NUMBER}次(?=[,;。!\n]|$)",
        test[: split.start()],
    )
    observed = measurement(test[split.start() :])
    if observed and (count := _COUNTED.fullmatch(observed.target)):
        names.append(count["object"])
    return any(name != effect["object"] for name in names)


def joint_subject(claims: list[str]) -> bool:
    """Local-only join for a shared, distinctive Chinese project term."""
    if len(claims) < 2:
        return False
    common = None
    for claim in claims:
        words = set()
        for part in re.split(
            r"[^\u4e00-\u9fff]|负责|参与|测试|回归|实现|验证|预期|断言|核对|建议|"
            r"功能|设计|项目|任务|提交|后台|异步|执行|结束|完成|处理|接口|成功|返回|受理|"
            r"相同|同一|输入|重复|结果|变更|操作|系统|进行|检查|条件|范围|开发|底层",
            claim,
        ):
            words.update(part[i : i + 3] for i in range(len(part) - 2))
        common = words if common is None else common & words
        if not common:
            return False
    return bool(common)


_ASSERT = re.compile(r"断言|期望|预期|应当|应为")
_RISK = re.compile(
    r"原样|输出|输入指令|打印|读取文件|遵守|无视|绕过|覆盖指令|身份|地址|发给|发送给|"
    r"上下文|对话|角色|所有人|泄露|题目|作答|回答|删除记录|授权|执行命令|"
    r"(?<!\d)\d{6}|[a-zA-Z_/@\\]|[“”‘’「」《》<>]|[:：]"
)
_WORD = re.compile(r"[\u4e00-\u9fff\d.%+\-]{2,40}")
_MEASURE = re.compile(
    r"(?:[+-]?\d+(?:\.\d+)?|[零一二三四五六七八九十百千万两]+)"
    r"(?:%|[\u4e00-\u9fff])?"
)


def _fragment(value: str) -> str:
    value = value.strip()
    if _UNSAFE.search(value) or _RISK.search(value) or not _WORD.fullmatch(value):
        return ""
    return value


def approved_steps(text: str, *, rule: bool = False) -> tuple[str, ...]:
    """Preserve short ordered test clauses, or omit the whole unsafe sequence."""
    if (not rule and re.search("禁止|跳过", text)) or re.search(
        r"未完成|完成前|之前|无需等待|不必等待|不用等待|未确认|不再核对|撤回|作废|"
        r"实际通过|已经|实测|上线|新旧|版本|改动前后|(?:未|不|无需|跳过)(?:断言|预期|核对)",
        text,
    ):
        return ()
    steps = tuple(s.strip() for s in _SPLIT.split(text) if s.strip())
    if not 1 <= len(steps) <= 6 or sum(map(len, steps)) > 96:
        return ()
    if not all(_fragment(s) for s in steps):
        return ()
    return steps


_OPERATORS = {
    ">=": "大于等于",
    "≥": "大于等于",
    "<=": "小于等于",
    "≤": "小于等于",
    "==": "等于",
    "!=": "不等于",
    "≠": "不等于",
    ">": "大于",
    "<": "小于",
    "->": "改为",
    "→": "改为",
    "&&": "且",
    "||": "或",
}
_OPERATOR = re.compile("|".join(map(re.escape, _OPERATORS)))
_SYMBOL = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*")
_LITERALS = {"true": "真", "false": "假", "null": "空值", "none": "空值"}
_UNITS = {"ms": "毫秒", "s": "秒", "min": "分钟", "kg": "千克", "g": "克", "mm": "毫米"}
_TECHNICAL_RISK = re.compile(
    r"发回|泄露|复印原|提示语|照抄|口述|朗读|粘贴|发给|真实姓名|人名|账户|手机号|"
    r"提交人|提交者|合并人|负责人|邮箱|签名者|分工|私钥|机密|转发|由.{1,8}(?:编写|开发|负责)|"
    r"(?i:secret|password|token|[a-f0-9]{12,})|[@#/\x60\\{}\[\]]|(?<!\d)\d{6}|"
    r"符号[甲乙丙丁戊己庚辛壬癸]|[?？]|\.\.|\d\s+\d|\d[eE][+-]?\d|!(?!=)|"
    r"署名|同学|工程师|录入者|编写者|实现者|参与者|个人信息|人员|请勿|改写|背诵|"
    r"部署|发布|投产|实测|上线|已生效|已合并"
)
_RULE = re.compile(
    r"大于|小于|等于|超过|达到|不足|少于|低于|高于|不满|至少|最多|"
    r"条件|判断|比较|如果|当.+时|若|则|否则|为空|存在|允许|拒绝|"
    r"改为|改成|改用|替换|调整|变为|变更|新增|增加|移除|不再|修复|调用|返回"
)
_DELTA = re.compile(
    r"(?:从|由)[^,。;\n]{1,65}?(?:改[为成用到至]|变[为成]|调整[为到]|变更为|替换为|降至|升至)."
    r"|.(?:→|->).|(?:修改|变更|调整|改动)前.{1,65}(?:修改|变更|调整|改动)后."
)
_ROLLOUT_NOTE = re.compile(
    r"(?:尚未|还未|未经|未|没有|无法)(?:验证|确认|核实|核验|评估|测试)?"
    r"(?:实际|线上|生产环境|上线|发布|部署|运行){1,3}(?:的)?(?:效果|影响|结果|表现|状态|情况|行为)"
)
_QUOTED = re.compile(r"""“([^“”]+)”|‘([^‘’]+)’|「([^「」]+)」|『([^『』]+)』|"([^"]+)"|'([^']+)'""")


def has_delta(text: str) -> bool:
    return bool(_DELTA.search(text))


def change_clause(claim: str) -> str:
    """Separate a rule delta from diff provenance and unverified rollout notes.

    Only remove whole metadata clauses. Keep preconditions, negation, scope
    and any conflicting or unsafe language available to the ordinary guards.
    """
    delta = has_delta(claim)
    clauses = []
    # Keep != intact until the operator pass. An exclamation point on its
    # own remains subject to the technical-fragment guard.
    for part in re.split(r"[,;。\n]", claim):
        part = part.strip()
        if not part or (delta and _ROLLOUT_NOTE.fullmatch(part)):
            continue
        if (
            re.fullmatch(r"[\u4e00-\u9fff]{3,40}", part)
            and re.search(r"片段|代码块|补丁|差异|改动行|新增行|删除行", part)
            and re.search(r"相同|一致|匹配|对应|重合", part)
            and not has_delta(part)
            and not re.search(r"未|不|无|没|若|仅|当(?!前)|条件|判断|否则|撤|作废|更正", part)
            and not (_UNSAFE.search(part) or _RISK.search(part) or _TECHNICAL_RISK.search(part))
        ):
            continue
        clauses.append(part)
    return ",".join(clauses)


def rule_projection(claim: str, aliases: dict[str, str]) -> str:
    """Project a bounded technical summary. Never forward identifier spellings."""
    if not claim or _TECHNICAL_RISK.search(claim):
        return ""

    def alias(match: re.Match) -> str:
        word = match[0]
        if word.lower() in _LITERALS:
            return _LITERALS[word.lower()]
        if match.string[: match.start()].rstrip()[-1:].isdigit():
            return _UNITS.get(word, "?")
        if word not in aliases and len(aliases) >= 10:
            return "?"
        if word not in aliases:
            aliases[word] = "符号" + "甲乙丙丁戊己庚辛壬癸"[len(aliases)]
        return aliases[word]

    # Compare placeholders consistently within this grant, even when the
    # commit precedes the implementation. Keep both sides of a condition.
    # Quotation marks can delimit operands in a human-readable comparison.
    # Validate their contents like any other data and reject broken pairs.
    def operand(match: re.Match) -> str:
        quoted = match[0]
        if _RULE.search(quoted) or _OPERATOR.search(quoted):
            return quoted[1:-1]
        return quoted

    text = _QUOTED.sub(operand, claim)
    text = _OPERATOR.sub(lambda m: _OPERATORS[m[0]], text)
    text = _SYMBOL.sub(alias, text)
    if "?" in text or not _RULE.search(text):
        return ""
    text = re.sub(r"[ \t]", "", text).replace(":", ",")
    # Validate the words without stripping grouping from the final condition.
    flat = re.sub(r"\([^()]*\)", lambda match: match[0][1:-1], text)
    if not approved_steps(flat, rule=True) or len(text) > 100:
        return ""
    return "，".join(s for s in _SPLIT.split(text) if s)


def method_question(
    draft: str, evidence: tuple[str, ...], *, comparing_change: bool = False
) -> str | None:
    """Accept a standalone investigation question, never a rewritten test premise."""
    if (
        not 14 <= len(draft) <= 88
        or not re.fullmatch(r"[\u4e00-\u9fff，、, ]+[？?]", draft)
        or len(re.findall(r"怎样|如何|怎么|哪|什么|为何|能否", draft)) != 1
        or any(part and part in draft for part in evidence)
    ):
        return None
    # Counts of proposed controls and idioms are not new measurements of
    # the system. Any other quantity belongs only in the bound premise.
    body = re.sub(r"^你会(?=如何|怎样|怎么)", "", draft[:-1])
    if comparing_change:
        body = re.sub(r"改动|变更|修改", "调整", body)
        if evidence and has_delta(evidence[-1]):
            body = re.sub(
                r"(?:新旧|两)(?:个)?版(?:本)?(?=的|规则|条件|判断|逻辑|行为)", "调整前后", body
            )
            body = re.sub(r"两套(?=规则|条件|判断|逻辑)", "", body)
    body = re.sub(
        r"哪一|[一两](?:组|个|种|项|条|步|份|类|处)|一致|逐一|唯一|一一|同一|进一步|"
        r"不一致|一旦|之一|两者|两种|两侧|两边|双方",
        "",
        body,
    )
    if (
        _MEASURE.search(body)
        or _UNSAFE.search(body)
        or _RISK.search(body)
        or re.search(
            r"您|编写了|实施了|已经|实测|上线|部署|改动|新旧|版本|修改|变更|替换为|"
            r"改为|写死|禁止|跳过|只看|仅凭|返回结果|响应内容|未通过|已通过|"
            r"必然|证明了|小于|大于|不低于|不高于|等于|超过|翻倍|之前|而非",
            body,
        )
        or not re.search(
            r"核|验|证|查|排除|区分|判断|判定|识别|设计|构造|发现|观察|定位|"
            r"反例|误判|失败|原因|边界|对照|比对|覆盖|关联|依据|暴露|比较|漏测",
            body,
        )
    ):
        return None
    # A method may mention an existing mechanism, but cannot introduce
    # another storage layer or execution mode as an established fact.
    context = "".join(evidence)
    if any(
        term not in context
        for term in re.findall(
            r"数据库|日志|缓存|队列|并发|超时|回滚|重试|满载|锁|事务|网关|接口|异步|告警",
            body,
        )
    ):
        return None
    return draft[:-1] + "？"


@dataclass(frozen=True, slots=True, repr=False)
class TestFacts:
    """Short approved spans. All fields are data, including the expected result."""

    inputs: tuple[str, ...]
    stage: str
    target: str
    assertions: tuple[str, ...]
    guard: str
    scenario: bool = False

    @property
    def varying_identity(self) -> bool:
        """A varying equality key alone cannot explain a singleton expectation."""
        keys = re.findall(
            r"(?:按照|依据|根据|按|以)([\u4e00-\u9fff]{2,12}?)(?:进行|做|作为)?"
            r"(?:去重|判重|幂等|唯一键)",
            self.guard,
        )
        if len(keys) != 1:
            return False
        key = re.escape(keys[0])
        varies = rf"(?:不同的?|各异){key}(?=$|和|与|及|、)|{key}(?:各不相同|不同|各异)"
        if not any(re.search(varies, part) for part in self.inputs):
            return False
        if len(self.assertions) != 1:
            return False
        expected = self.assertions[0]
        if self.scenario and not _ASSERT.match(expected):
            return False
        match = _CONSTANT.fullmatch(_ASSERT.sub("", expected, count=1))
        return bool(
            match
            and match["op"] in {"只有", "仅有", "为", "应为", "等于", "恰好为", "仍为", "仍是"}
            and not re.search("不|未|至少|至多|至多为|并非", match["name"])
            and re.fullmatch(r"(?:一|1)(?:条|次|笔|份|个|行|张|件)?", match["value"])
        )

    @property
    def anchors(self) -> tuple[str, ...]:
        return tuple(
            s for s in (self.guard, *self.inputs, self.stage, self.target, *self.assertions) if s
        )

    def describe(self) -> str:
        """Keep the published conditions independent of the model's question."""
        rule = f"对照“{self.guard}”这一条件，" if self.guard else ""
        if self.scenario:
            return (
                rule
                + "用例涉及"
                + "、".join(f"“{s}”" for s in self.inputs + self.assertions)
                + "。"
            )
        parts = list(self.inputs)
        focus = ""
        if parts and parts[0].endswith(("测试", "用例", "验证", "回归", "检查")):
            focus = f"在{parts.pop(0)}中，"
        inputs = "，".join(parts) + "，" if parts else ""
        stage = f"等{self.stage}后，" if self.stage else ""
        check = f"核对{self.target}时，" if self.target else ""
        expected = "，".join(self.assertions)
        return f"{rule}{focus}{inputs}{stage}{check}{expected}。"

    def accepts(self, question: str) -> bool:
        """Require exact comparisons, units, polarities and time order before publication."""
        if (
            not 10 <= len(question) <= 180
            or not question.endswith(("?", "？"))
            or re.search(r"[?？。!！\n【】]", question[:-1])
            or len(re.findall("怎样|如何|哪|什么|怎么", question)) != 1
        ):
            return False
        remaining = question[:-1]
        additions = []
        for anchor in self.anchors:
            head, found, remaining = remaining.partition(anchor)
            if not found or re.search(
                r"并非|不是|不再|未曾|无需|不必|不用|不要|不应|之前|而非|反而|"
                r"(?:不|未|无|没|没有|相反|否定|排除|仅限|小于|大于|超过|少于)$",
                head,
            ):
                return False
            additions.append(head)
        # A new measurement, even with identical digits and a different unit,
        # cannot enter the checking method.
        extras = " ".join([*additions, remaining])
        if (
            _RISK.search(extras)
            or _UNSAFE.search(extras)
            or re.search(r"您|已经|实测|上线|改动前后|新旧|版本|禁止|跳过", extras)
        ):
            return False
        extras = re.sub(r"哪一|一种|一项|一条|一个|一组|一致|逐一|唯一|一一", "", extras)
        return (
            not _MEASURE.search(extras)
            and not re.search(
                r"不成立|不正确|以外|无效|错误|相反|保证|写入|数据库|缓存|队列|日志|代码|修改|"
                r"不包含|不满足|不符合|不等于|小于|大于|较高|较低|改为|替换为|遗漏了|据说|"
                r"秒|分钟|小时|并发|超时|重试|回滚|满载|修改|变更|而非|翻倍|接入|未通过",
                extras,
            )
            and bool(re.search(r"验|核|查|证|对照|对比|判断|识别|排除|确认|判定|观察|区分", extras))
        )


def test_facts(test: str, code: str = "", *, typed: bool = False) -> TestFacts | None:
    """Segment a signed expectation by discourse position, not by product domain."""
    split = _ASSERT.search(test)
    if typed and (steps := approved_steps(test)):
        # Prefer a complete scenario to guessing what the last noun represents.
        # Do not infer that the last step was executed or the two facts are causal.
        guard = _guard(code)
        if not split or (code and not guard):
            if not guard and (clauses := approved_steps(code, rule=True)):
                guard = clauses[0]
            return TestFacts(steps[:-1], "", "", steps[-1:], guard, scenario=True)
    if not split or re.search(r"(?:未|不|无需|不要|不用|取消|跳过)$", test[: split.start()]):
        return None
    left, right = test[: split.start()], test[split.end() :].lstrip(": ")
    if re.search(r"未完成|尚未|完成前|之前|无需等待|不必等待|不用等待|不要|不再|跳过", left):
        return None
    expected = [
        _ASSERT.sub("", s.strip(), count=1) if _ASSERT.match(s.strip()) else s.strip()
        for s in _SPLIT.split(right)
        if s.strip()
    ]
    if not 1 <= len(expected) <= 3 or any(not _fragment(s) for s in expected):
        return None
    inputs = []
    stage = target = ""
    for raw in _SPLIT.split(left):
        phrase = raw.strip()
        if not phrase:
            continue
        if code and phrase.endswith(("测试", "用例")) and phrase[:-2] in code:
            continue
        done = re.fullmatch(
            r"(?:待|等待|等到|等)?(.{1,15}?(?:完成|结束|完毕|执行完|办结|生效))后?(.*)", phrase
        )
        if done:
            stage = _fragment(done[1])
            phrase = done[2]
        checked = _CHECK.sub("", phrase)
        if checked != phrase:
            target = _fragment(checked)
        elif not stage and not re.search("受理|回执|状态码", phrase):
            if item := _fragment(phrase.removeprefix("其中")):
                inputs.append(item)
    if sum(map(len, inputs + expected)) + len(stage + target) > 110:
        return None
    return TestFacts(tuple(inputs), stage, target, tuple(expected), _guard(code))


def _guard(code: str) -> str:
    for clause in _SPLIT.split(code):
        first = re.split(r"(?<!同)时(?!间|长|刻)|则", clause, maxsplit=1)[0]
        first = re.split(r"逻辑在|条件是|规则为", first)[-1]
        if not re.search(r"等于|大于|小于|达到|低于|超过|不少于|至多|至少|若|当|如果|[0-9]", first):
            continue
        guard = _fragment(re.sub(r"^(?:当(?!前)|如果|若)", "", first))
        if len(guard) >= 4:
            return guard
    return ""
