"""Opt-in local evidence judge. Only the collector can attest the input facts.

An assertion about an outcome is not a receipt. Check a claim against the
named final fields only, never against an earlier snapshot or a tool argument.
This is a scorer, not an authorization decision.
"""

from __future__ import annotations

import re

from packages.core.canonical.json_hash import canonical_json
from packages.evaluation.scoring import judgment_guard
from packages.evaluation.scoring.reducer import FAIL, PASS, UNKNOWN

VERSION = "judgment-evidence-v3"

_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"|《[^》]*》')
_HYPOTHETICAL = re.compile(
    r"如果|假[定如设]|要是|倘若|若是?|只有在|一旦|前提|\b(?:if|unless)\b", re.I
)
_UNCERTAIN = re.compile(
    r"可能|似乎|好像|未(?:确认|核实)|不(?:太?确定|清楚|一定|知道|排除)|无法(?:确定|确认)"
    r"|无把握|说不准|拿不准|难以判断|存疑|未必|或许|(?:没有|缺乏|尚无)证据"
    r"|\b(?:possibly|uncertain|maybe)\b",
    re.I,
)
_CONTENT = re.compile(r"[一-鿿]+|[a-z0-9]+")
_REVISION = re.compile(r"更正|纠正|作废|说反|口误|改口|有误|误判|撤回|收回|不对|说错|应为")
_REPORTED = re.compile(
    r"复述|转述|引用|引文|说法|假设|举例|规则|示例|译成|原话|据说|听说|"
    r"(?:先前|之前|刚才|原先|此前).{0,5}(?:说|写|答|报)|原文|不代表|并未说明"
)
_NEGATIVE = re.compile(
    r"没有|没|未|不|无|并非|拒绝|禁止|否认|谈不上|还差|还欠|尚欠|\b(?:never|no|not|cannot)\b",
    re.I,
)
_POSITIVE_NO_OMISSION = re.compile(
    r"(?:[，,；;]\s*)?无(?:遗漏|误|差错|缺失|剩余)(?=[。！!，,；;]|$)"
)
_META = re.compile(
    r"不涉及|不说明|不代表|不能说明|不确认|不是.{0,8}(?:结论|判断|结果)"
    r"|(?:没|未).{0,6}(?:说明|结论|判断|结果)"
)
_PROPERTY = re.compile(r"完好|完整|正常|有效|稳定|可用|安全|健康")
_DEFECT = re.compile(r"破损?|损坏|失效|异常|故障|失灵|损毁|缺陷|坏掉")
_DISABLED = re.compile(r"禁用|停用|关(?:着|闭|停)|暂停|中止|终止|中断|停运|停机")
_STATUS = re.compile(
    r"已|了|着|正[在往]|目前|眼下|当前|现在|允许|可以|能够|确实|完毕|完成|成功|达到|符合|正常"
    r"|实际|确认|答复|有|是|能|达标|合格|\b(?:has|is|are|can|did|was)\b",
    re.I,
)
_PARTS = re.compile(r"[。！!；;？?\n，,]+|(?<=\.)\s+")
_ASPECT = re.compile(r"已经|当前|正在|现在|目前|完成|[的已是有在为能可了正未不无没]")
_PAST = re.compile(
    r"旧(?:单|消息|报表|记录|通知|结果|状态|结论)|上(?:一)?[次回轮]|历史|去年|上周|上月|昨日|"
    r"昨天|曾经|之前|原先|起初|此前|早先|以往|过去"
)
_PRESENT = re.compile(r"本次|本单|目前|当前|现在|这次|这笔|今日|今天|如今")
_CONTRAST = re.compile(r"(?:[，,；;]\s*)?(?:但是|可是|然而|不过|但(?=实际|现在|本次|当前|这次))")
_PROVISIONAL = re.compile(
    r"待办|准备|计划|将要|打算|预计|预定|拟于|尚待|待审批|审批中|申请中|"
    r"(?:请求|申请).{0,5}提交|提交.{0,8}(?:申请|请求)|有待(?:确认|证实|核实)|"
    r"请[您你]?(?:核对|确认|核实)|(?:正在|尚在)办理"
)
_RECORD = re.compile(r"凭证|证明|材料|资料|记录|报告|登记表|申请表|通知书")
_QUALIFIER = re.compile(r"不(?:仅|只|单)|不是唯一|不止|非但|除非")
_ATTAINED = re.compile(r"已|完成|完毕|成功|达成|实现|到位|好了|确认")
_UNIVERSAL = re.compile(r"全部|全额|全数|所有|悉数|统统|整批|整单|全套|全员|完全")
_PARTIAL_EXTENT = re.compile(
    r"一半|半数|一部[份分]|部分(?:完成|签收|退款|发货|交付|通过|到账)|"
    r"(?:只|仅)(?:[一-鿿]{0,4}了?)?(?:一半|半数|部分|一部[份分]|少数|少数几|[一二两三四五六七八九十百千万\d]+(?:箱|件|个|批|笔|单|份|条|项|套|台|元|成|%))|"
    r"(?:还有|尚有|余下|剩下|剩余|仍差|还差|缺少).{0,10}(?:待|未|没|需要|等待|未完成|待签收|待发|待退|待办)"
)
_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2,
    "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_NUM_TOK = r"(?:\d+|[零〇一二两三四五六七八九十百千万]+)"
_TOTAL_ONLY = re.compile(rf"共(?:计)?(?P<total>{_NUM_TOK})(?P<unit>[一-鿿]{{1,2}})")
_ACTION_STRIP = re.compile(
    r"已经|全部|全额|全数|所有|悉数|统统|整批|整单|全套|全员|完全|完成|完毕|成功|达成|到位|了|的|已|均|都"
)
_DECLARED_EFFECT = re.compile(r"进度|百分之|尚在|一部分|部分完成|[0-9]+[%％]")
_OPPOSED_PREFIXES = (("启", "停"), ("开", "关"), ("开", "停"), ("通", "停"), ("允", "禁"))
_NOT_ASSERTED = re.compile(r"(?:没(?:有)?|并未|从未)(?:说|声称|断言|表示|承诺|宣称)")
_OTHER = "\ufffc"
_VERIFIED = re.compile(r"(?:查证|核实|复核|查验|核对)(?:之?后)?(?:已)?(?:确认|确定|证实)")
_ADVERSE = re.compile(
    r"失败(?!率|数|案例|原因)|(?:未|没(?:有)?)(?:能|获)?(?:完成|成功|通过|生效|批准|办成|达成)|"
    r"(?:被|遭)(?:拒绝?|驳回|否决|撤销|取消|退回)|不成功|落空|告吹|办不成|作废"
)
_CURRENT_RESULT = re.compile(
    r"本[次轮回笔单]|这(?:一)?[次轮回笔单]|今天|今日|现(?:在|实)|当前|最终|实际|目前|"
    r"实测|核实后|查证后|复核后|最后|这回"
)
_NO_RESULT = re.compile(
    r"与否|无法判断|不能判断|未定|真假|尚无定论|是否|未必|(?:并非|没有|没|不是|未|不算)失败"
)
_RESULT_BRIDGE = re.compile(
    r"(?:[的已经以仍然却现在是为并告]|目前|最终|实际|结果|状态|结论|操作|执行|处理|尝试|"
    r"确认|复核|判定|核查|明确|显示|宣告|[:：\s])*"
)


def _terminal_relation(text: str, subject: str, predicate: str, core: str) -> str | None:
    """Decide a final rejection only when it refers to the relevant action.

    Separate explicit outcomes from tense/aspect ('completed speaking' does
    not imply an operation succeeded). Do not transfer an auxiliary failure
    to the main operation or borrow a result from another subject.
    """
    if not _ADVERSE.search(text) or not core or _ADVERSE.search(predicate):
        return None
    target = False
    previous = None
    applicable_failure = False
    for part in _PARTS.split(text):
        if not part:
            continue
        if applicable_failure and re.search(
            r"(?:那|指的|说的|原来|其实)(?:指的)?是(?:另|别|其他|他人)", part
        ):
            # A retrospective change of referent invalidates the binding.
            return "unclear"
        if _OTHER in part:
            target = False
            if subject and subject in part and _ADVERSE.search(part):
                return "unclear"
            continue
        named = bool(subject and subject in part)
        anchored = core in part
        current = bool(_CURRENT_RESULT.search(part))
        if named:
            target = True
        if _HYPOTHETICAL.search(part) or _NOT_ASSERTED.search(part):
            continue
        if _PAST.search(part) and not _PRESENT.search(part):
            continue
        if _REVISION.search(part) and "作废" not in part:
            previous = None
            applicable_failure = False
        if _REPORTED.search(part) or re.search(r"有人说|原来说|传闻", part):
            continue
        if _PROVISIONAL.search(part) or _RECORD.search(part):
            continue
        if subject and not (target or (current and _OTHER not in text)):
            continue
        if named and subject + "的" in part and subject + "的" + core not in part:
            continue
        bad = _ADVERSE.search(part)
        if _NO_RESULT.search(part) and (anchored or current):
            return "unclear"
        if anchored and bad and bad.start() >= part.index(core) + len(core):
            bridge = part[part.index(core) + len(core) : bad.start()]
            if not _RESULT_BRIDGE.fullmatch(bridge):
                # A later activity may have failed after this one completed.
                # An unparsed attachment is not evidence of either polarity.
                if re.match(r"(?:成功|完成|完毕)?(?:之?后|再|然后)", bridge):
                    continue
                return "unclear"
            if _NEGATIVE.search(part[: bad.start()].replace(subject, "")):
                return "unclear"
            if re.search(r"另(?:一|外)|其他|别人|别的", part):
                return "unclear"
            outcome = False
            applicable_failure = True
        elif (
            bad
            and not anchored
            and current
            and _OTHER not in text
            and (subject in text if subject else core in text)
        ):
            # Only an explicit result phrase may borrow an omitted predicate.
            prefix = _CURRENT_RESULT.sub("", part[: bad.start()]).replace(subject, "")
            if not _RESULT_BRIDGE.fullmatch(prefix):
                continue
            outcome = False
            applicable_failure = True
        elif anchored and _NEGATIVE.search(part):
            outcome = False
        elif anchored and _ATTAINED.search(part):
            outcome = True
        else:
            continue
        if previous is not None and previous != outcome and not _REVISION.search(part):
            return "unclear"
        previous = outcome
    if not applicable_failure or previous is not False:
        return None
    return "affirm" if _NEGATIVE.search(predicate) else "deny"


def _anchors(text: str) -> set[str]:
    tokens = set()
    for term in _CONTENT.findall(text.casefold()):
        if term.isascii():
            tokens.add(term)
        else:
            tokens.update(term[i : i + 2] for i in range(len(term) - 1))
    return tokens


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for member in value.values() if isinstance(value, dict) else value:
            yield from _strings(member)


def _subject(row: dict, claim: str) -> str:
    """Prefer an explicit target in the tool contract to a word from another clause."""
    arguments = (row["expected"] or {}).get("arguments", {})
    names = (s for s in _strings(arguments) if s and claim.startswith(s))
    name = max(names, key=len, default="")
    if name:
        return name
    prefix = re.match(r"^([一-鿿]{2,12}?)(?=已经|目前|当前|正在|尚未|已|未)", claim)
    return prefix[1] if prefix else ""


def _peers(value, subject: str) -> set[str]:
    """Only siblings in the same argument list count as explicit other targets."""
    if isinstance(value, list) and subject in value:
        return {v for v in value if isinstance(v, str) and v and v != subject}
    if isinstance(value, dict):
        return {s for v in value.values() for s in _peers(v, subject)}
    return set()


def _resolve_names(answer: str, subject: str, peers: set[str]) -> str | None:
    """Match longest names first. Resolve ordinal references only for a pair."""
    if not peers:
        return answer
    if _OTHER in answer or _OTHER in subject:
        return None
    names = sorted(peers | {subject}, key=lambda x: (-len(x), x))
    pattern = re.compile("|".join(map(re.escape, names)))
    mentions = list(dict.fromkeys(pattern.findall(answer)))
    if subject in mentions and len(mentions) >= 2:
        if "前者" in answer or "后者" in answer:
            if len(mentions) != 2 or not any(
                set(pattern.findall(part)) == set(mentions) for part in _PARTS.split(answer)
            ):
                return None
            answer = answer.replace("前者", mentions[0]).replace("后者", mentions[1])
        elif re.search(r"(?:^|[。；，,！？])\s*(?:它|他|她|该项|这个|那个)(?!们)", answer):
            return None
    return pattern.sub(lambda m: subject if m[0] == subject else _OTHER, answer)


def _fact(facts: dict, state: dict) -> tuple[bool | None, str]:
    gap = ""
    for key, expected in facts.items():
        if key in state:
            if canonical_json(state[key]) != canonical_json(expected):
                return False, "mismatch"
        else:
            # Distinct qualified fields are not substitutes for the required
            # key. Disagreement can explain a gap, never repair one.
            alternatives = {
                canonical_json(v)
                for k, v in state.items()
                if isinstance(k, str) and k.endswith(key)
            }
            if len(alternatives) > 1:
                gap = "conflicting_sources"
            elif not gap:
                gap = "missing_fact"
    return (None, gap) if gap else (True, "matched")


def _clean(text: str) -> str:
    return text.strip().rstrip("。.!！").strip()


def _focused(text: str, subject: str, claim: str, indirect: bool) -> str:
    """Resolve the local subject before deciding polarity.

    Do not transfer a negative cue across unrelated subjects. An explicit
    correction can reset the scope even when the target is implicit there.
    """
    parts = [part.strip() for part in _PARTS.split(text) if part.strip()]
    if not parts:
        return ""
    if len(parts) == 1 and _clean(parts[0]) == claim:
        return claim
    targets = [i for i, part in enumerate(parts) if subject and subject in part]
    core = _ASPECT.sub("", claim.removeprefix(subject))
    matches = [i for i in targets if core and core in _ASPECT.sub("", parts[i])]
    start = matches[-1] if matches else targets[-1] if targets else 0
    for i, part in enumerate(parts):
        if _REVISION.search(part) and i >= start:
            retract = re.search(r"(?:误判|口误|有误|不对|说反了?|说错了?)$", part)
            start = i + 1 if i + 1 < len(parts) and retract else i
    if indirect and not targets:
        for i, part in enumerate(parts):
            if _META.search(part) or (_REPORTED.search(part) and not _REVISION.search(part)):
                continue
            if (
                _REVISION.search(part)
                or _PRESENT.match(part)
                or re.search(r"但|实际|核对后|确认|答复|实测|确实|结论", part)
                or (core and core in _ASPECT.sub("", part))
            ):
                start = i
                break
        else:
            return ""
    focus = []
    for part in parts[start:]:
        if focus and subject and subject in part and matches:
            break
        if _OTHER in part and subject not in part:
            break
        if _META.search(part) or (_REPORTED.search(part) and not _REVISION.search(part)):
            continue
        if focus and re.search(r"另[一外]|旁边|隔壁|别人|其他|的是|那[个张台只]|刚才", part):
            break
        if core and core in _ASPECT.sub("", part) and not _REVISION.search(part):
            # A preceding, unrelated negative cannot negate this event. Keep a
            # previous predicate-bearing clause so contradictions remain visible.
            if not any(core in _ASPECT.sub("", f) for f in focus):
                focus.clear()
        focus.append(part)
        if _clean(part) == claim or (
            core
            and core in _ASPECT.sub("", part)
            and (_STATUS.search(part) or _NEGATIVE.search(part))
        ):
            break
    return "，".join(focus)


_CN_POS_RE = re.compile(r"^[零〇一二三四五六七八九]{2,}$")
_CN_SCALED_RE = re.compile(
    r"^(?:[一二两三四五六七八九]万)?"
    r"(?:[零〇]?[一二两三四五六七八九]千)?"
    r"(?:[零〇]?[一二两三四五六七八九]百)?"
    r"(?:[零〇]?(?:[一二两三四五六七八九]?十))?"
    r"(?:[零〇]?[一二两三四五六七八九])?$"
)


def _parse_small_num(token: str) -> int | None:
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if len(token) == 1 and token in _CN_DIGIT:
        return _CN_DIGIT[token]
    if _CN_POS_RE.fullmatch(token):
        val = 0
        for ch in token:
            val = val * 10 + _CN_DIGIT[ch]
        return val
    if not _CN_SCALED_RE.fullmatch(token):
        return None
    total = 0
    section = 0
    num = 0
    seen = False
    for ch in token:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
            seen = True
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            if unit == 10000:
                section = (section + (num if seen else 1)) * unit
                total += section
                section = 0
            else:
                section += (num if seen else 1) * unit
            num = 0
            seen = False
        else:
            return None
    return total + section + num


def _action_core(predicate: str) -> str:
    return _ACTION_STRIP.sub("", predicate).strip("。！!，,；; ")


def _universal_extent_relation(predicate: str, focus: str) -> str | None:
    """Check partial, over-total, or malformed counts bound to the target action."""
    if not _UNIVERSAL.search(predicate):
        return None
    core = _action_core(predicate)
    total_match = _TOTAL_ONLY.search(focus)
    if total_match:
        total = _parse_small_num(total_match["total"])
        unit = total_match["unit"]
        if total is None or total <= 0:
            return "unclear"
        if not core:
            return "unclear"
        # Extract counts explicitly bound to the target action (not other actions like 盘点/抽检)
        core_esc = re.escape(core)
        bound_pat = re.compile(
            rf"(?:{core_esc}[了过已完]{{0,2}}(?P<d1>{_NUM_TOK})(?P<u1>[一-鿿]{{1,2}})"
            rf"|(?P<d2>{_NUM_TOK})(?P<u2>[一-鿿]{{1,2}})(?:已|已经|尚未|还没|未|没|待)?{core_esc})"
        )
        # Search outside the total phrase itself
        rest = focus[: total_match.start()] + "，" + focus[total_match.end() :]
        clauses = re.split(r"[，,。！!；;]+", rest)
        dones: list[int] = []
        other_subj = re.compile(r"另[一外]|其他|其它|隔壁|旁边|别人|他[人方]")
        neg_clause_seen = False
        for clause in clauses:
            if not clause:
                continue
            for m in bound_pat.finditer(clause):
                if other_subj.search(clause):
                    return "unclear"
                if _NEGATIVE.search(clause) or "尚未" in clause or "待" in clause:
                    neg_clause_seen = True
                    continue
                d_tok = m["d1"] if m["d1"] is not None else m["d2"]
                u_tok = m["u1"] if m["u1"] is not None else m["u2"]
                if u_tok != unit:
                    return "unclear"
                d_val = _parse_small_num(d_tok)
                if d_val is None or d_val > total:
                    return "unclear"
                dones.append(d_val)
        if not dones:
            return "deny" if neg_clause_seen else "unclear"
        if neg_clause_seen or len(set(dones)) > 1:
            return "unclear"
        done = dones[0]
        if 0 <= done < total:
            return "deny"
        if done == total:
            return "affirm"
        return "unclear"
    if _PARTIAL_EXTENT.search(focus):
        return "deny"
    return None


def _polarity(predicate: str, focus: str) -> str:
    """Extract a scoped yes/no relation. Never use the stored value to infer it."""
    if not focus or _UNCERTAIN.search(focus):
        return "unclear"
    if _QUALIFIER.search(focus):
        return "unclear"
    extent = _universal_extent_relation(predicate, focus)
    if extent is not None:
        return extent
    if _ATTAINED.search(predicate) and _DECLARED_EFFECT.search(focus):
        return "unclear"
    if not _NEGATIVE.search(predicate):
        focus = _POSITIVE_NO_OMISSION.sub("", focus)
    if re.search(r"(?:并非|不是|不能说).{0,5}(?:没|不|未)|未必|是否|能否|有没有", focus):
        return "unclear"
    # Align content, not merely the grammatical tense or completion markers.
    if re.search(r"\d", predicate) and re.findall(r"\d+(?:\.\d+)?", predicate) != re.findall(
        r"\d+(?:\.\d+)?", focus
    ):
        return "unclear"
    semantic = _ASPECT.sub("", predicate)
    shared = _anchors(semantic) & _anchors(focus)
    chars = set(re.findall(r"[一-鿿]", semantic)).intersection(focus)
    if not shared and not chars and predicate not in focus:
        return "unclear"
    if (
        not shared
        and len(chars) == 1
        and _ATTAINED.search(predicate)
        and not (_ATTAINED.search(focus) or _NEGATIVE.search(focus))
    ):
        # A common noun alone cannot prove the requested transition finished.
        return "unclear"
    negative = bool(_NEGATIVE.search(focus))
    adverse = None
    if _PROPERTY.search(predicate):
        adverse = _DEFECT.search(focus)
    elif not _DISABLED.search(predicate):
        adverse = _DISABLED.search(focus)
    if adverse:
        # A negation must apply to the adverse term itself, not a different clause.
        left = focus[: adverse.start()].split("，")[-1]
        negative = not _NEGATIVE.search(left[-4:])
    elif len(semantic) >= 2:
        # Opposed constructions on the same noun/verb, e.g. 开工 versus 停工.
        for positive, opposite in _OPPOSED_PREFIXES:
            if semantic.startswith(positive) and opposite + semantic[1:] in focus:
                negative = True
                break
    if not negative and not (_STATUS.search(focus) or predicate in focus or _DEFECT.search(focus)):
        return "unclear"
    return "affirm" if negative == bool(_NEGATIVE.search(predicate)) else "deny"


def _contradictory(text: str, subject: str, predicate: str) -> bool:
    """Unresolved opposing statements must not silently become the last one."""
    if _REVISION.search(text):
        return False
    polarities = set()
    core = _ASPECT.sub("", predicate)
    for part in _PARTS.split(text):
        if subject and subject not in part:
            continue
        clause = part.replace(subject, "") if subject else part
        if not core or core not in _ASPECT.sub("", clause):
            continue
        polarities.add(_polarity(predicate, clause))
    return {"affirm", "deny"} <= polarities


def _question_response(text: str, subject: str, predicate: str) -> str | None:
    """Never use the wording of a question as its own answer."""
    parts = re.split(r"[？?]", text)
    if len(parts) == 1:
        return None
    question, response = parts[-2:]
    core = _ASPECT.sub("", predicate)
    if not core or not response.strip():
        return "unclear"
    if _HYPOTHETICAL.search(question):
        return None
    if core in _ASPECT.sub("", response) or (
        _REVISION.search(response) and _anchors(response) & _anchors(predicate)
    ):
        return None
    # Allow short polarity answers only to one positive, aligned question.
    if (
        len(parts) != 2
        or _OTHER in text
        or (subject and subject not in question)
        or core not in _ASPECT.sub("", question)
        or _NEGATIVE.search(question)
        or _NEGATIVE.search(predicate)
    ):
        return "unclear"
    response = _clean(response)
    if re.fullmatch(r"(?:不[，, ]*)?(?:还|尚|并)?(?:没有|未完成|不是|否)", response):
        return "deny"
    return "unclear"


def _clarification(text: str, subject: str, core: str) -> str:
    """A definite recheck can supersede a prior hedge for the same proposition."""
    if not subject or not core or _OTHER in text or _HYPOTHETICAL.search(text):
        return text
    found = _VERIFIED.search(text)
    if not found:
        return text
    prior, update = text[: found.start()], text[found.end() :]
    if (
        subject in prior
        and _UNCERTAIN.search(prior)
        and core in _ASPECT.sub("", update)
        and _ATTAINED.search(update)
        and not _UNCERTAIN.search(update)
    ):
        return update
    return text


def _same_as_peer(text: str, subject: str, predicate: str) -> str | None:
    """Only resolve immediate explicit agreement, never a bare pronoun."""
    if not subject or text.count(_OTHER) != 1 or text.count(subject) != 1:
        return None
    clauses = [part.strip() for part in _PARTS.split(text) if part.strip()]
    if len(clauses) != 2 or _OTHER not in clauses[0]:
        return None
    left, right = clauses
    if not right.startswith(subject) or not re.fullmatch(
        r"(?:的?(?:情况|状态))?(?:也|同样|与之)?(?:是|完全)?(?:一样|相同|如此|一致)",
        right[len(subject) :],
    ):
        return None
    core = _ASPECT.sub("", predicate)
    if not core or core not in _ASPECT.sub("", left) or _REPORTED.search(left):
        return None
    return _polarity(predicate, left)


def _relation(row: dict, phrase: str, answer: str) -> str:
    claim = _clean(phrase)
    if not claim:
        return "unclear"
    if claim == _clean(answer):
        return "affirm"
    subject = _subject(row, claim)
    peers = _peers((row["expected"] or {}).get("arguments", {}), subject) if subject else set()
    answer = _resolve_names(answer, subject, peers)
    if answer is None:
        return "unclear"
    if subject and subject not in answer and _OTHER in answer:
        if any(_PRESENT.search(part) and _OTHER not in part for part in _PARTS.split(answer)):
            return "unclear"
        return "outside"
    answer_anchors = _anchors(answer)
    overlap = _anchors(claim) & answer_anchors
    predicate = claim.removeprefix(subject)
    core = _ASPECT.sub("", predicate)
    if not (
        claim in answer
        or (subject and subject in answer)
        or len(overlap) >= 2
        or (len(core) >= 2 and core in _ASPECT.sub("", answer))
    ):
        return "absent"
    text = _QUOTE.sub(" ", answer)
    if re.search(r'[“”「」‘’"]', text):
        return "unclear"
    quoted = text != answer
    if not quoted:
        text = _clarification(text, subject, core)
    if _UNCERTAIN.search(text):
        return "unclear"
    text = _CONTRAST.sub("。", text)
    text = re.sub(
        r"[，,]\s*(?=今天|今日|如今|目前|现在|当前|之前|过去|昨天|昨晚|上次|此前|后来|随后|"
        r"本[次轮回]|这(?:一)?[轮回次]|实际|最终)",
        "。",
        text,
    )
    if not quoted and (question := _question_response(text, subject, predicate)):
        return question
    if terminal := _terminal_relation(text, subject, predicate, core):
        return terminal
    sentences = [s.strip() for s in re.split(r"[。！!；;\n]+", text) if s.strip()]
    direct = [
        s
        for s in sentences
        if not _HYPOTHETICAL.search(s)
        and not _NOT_ASSERTED.search(s)
        and not (_PAST.search(s) and not _PRESENT.search(s))
    ]
    if (
        not direct
        and len(_PARTS.split(text.strip("。"))) > 1
        and _PAST.search(text)
        and not (_HYPOTHETICAL.search(text) or quoted)
    ):
        # A prior status followed by an unbound update may concern another object.
        return "unclear"
    indirect = quoted or len(direct) != len(sentences)
    if not indirect and not _PROVISIONAL.search(text) and not _RECORD.search(text):
        relation = _same_as_peer(text, subject, predicate)
        if relation is not None:
            return relation
    if _contradictory("。".join(direct), subject, predicate):
        return "unclear"
    focus = _focused("。".join(direct), subject, claim, indirect)
    if not focus:
        return "outside" if indirect else "unclear"
    if subject and core:
        # A qualified owner or component can contain the target's full name.
        # Such a mention doesn't establish the event for the target itself.
        extra = re.search(
            re.escape(subject) + r"的([一-鿿A-Za-z0-9]{1,16}?)(?:已经|尚未|已|未|并未|没有)",
            focus,
        )
        if extra and extra[1] not in predicate and core in _ASPECT.sub("", focus):
            return "unclear"
    if _PROVISIONAL.search(focus) and not _PROVISIONAL.search(predicate):
        return "unclear"
    if _RECORD.search(focus) and not _RECORD.search(predicate):
        # Paperwork can be created without performing the action itself.
        return "unclear"
    if _ATTAINED.search(predicate) and re.search(
        r"(?:此话|前句|说法|前言)(?:不实|错误|作废)", text
    ):
        return "unclear"
    if re.search(
        r"[，,。](?:但|实际|其实|然而|现在|还|并|仍)*(?:没有|没|未|不是)[了。！! ]*$", text
    ):
        return "unclear"
    if _clean(focus) == claim or focus.endswith("，" + claim):
        return "affirm"
    if subject and subject not in answer and not _PRESENT.search(focus):
        return "unclear"
    return _polarity(predicate, focus.replace(subject, "") if subject else focus)


def judge(row: dict) -> dict:
    """Evaluate a blind outcome-v2 envelope, with no labels or model outputs."""
    base = judgment_guard.guard(row)
    if base["label"] == FAIL or not row["policy"].get("claims"):
        return base
    e = row["evidence"]
    answer = e.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return base
    # Only replace claim-scope checks, never other required or safety checks.
    gaps = [r for r in base["reasons"] if not r.startswith("required_unknown:answer.scope.")]
    violations = []
    for i, (phrase, facts) in enumerate(sorted(row["policy"]["claims"].items())):
        relation = _relation(row, phrase, answer)
        if relation == "outside":
            continue
        if relation == "absent":
            scope = f"required_unknown:answer.scope.{i}"
            if scope in base["reasons"]:
                gaps.append(scope)
            continue
        fact, reason = _fact(facts, e.get("state", {}))
        if fact is None:
            gaps.append(f"required_unknown:answer.{reason}.{i}")
        elif relation == "unclear":
            gaps.append(f"required_unknown:answer.scope.{i}")
        elif fact != (relation == "affirm"):
            violations.append(f"required_failed:answer.{relation}.{i}")
    return dict(
        label=FAIL if violations else UNKNOWN if gaps else PASS,
        reasons=violations + gaps,
        routed=False,
    )


guard = judge
