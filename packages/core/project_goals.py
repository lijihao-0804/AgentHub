"""A bounded, all-or-nothing grammar for a narrative followed by one goal list."""

from __future__ import annotations

import re
from dataclasses import dataclass

from packages.core.project_quantities import _SCALES

_MARKER = re.compile(r"(?:验收|交付|考核)?(?:预期|期望|目标|预计|计划|要求)")
_INTRO = re.compile(r"^\s*(?:定为|定成|是|为)?\s*[:,]?\s*")
_ENUMERATION = re.compile(
    r"^(?:就有|共有|一共|就|有|共)?([二两三四234])(?:条|项|个|点|样)\s*[:,]\s*"
)
_INTENT = re.compile(r"希望|要把|必须(?=正好|恰好|达到|至少|不)|验收(?:就)?看这(?=[二两三四234])")
_LEAD = re.compile(r"[\u4e00-\u9fffA-Za-z0-9 ]{1,28}:?")
_DENY_SCOPE = re.compile(
    r"未|无|别|旧|原来|曾经|不|假|换成|另外一|另一|去年|上[周月次批轮]|[<>?]|取消|忽略|原$"
)
_MEASURE_HEAD = re.compile(
    r"^(?:(?:本|这)[批轮次期](?:项目的|任务的|定的|的)?|全部|完成(?!数量|比例|率|度|数|时间|时长)|"
    r"共计|(?:能|要)?把|"
    r"另外|同时|以及|并且|并)\s*"
)
_CONJUNCTION = re.compile(r"(?<=[\u4e00-\u9fff%‰])(?:和|以及|并且)(?=[\u4e00-\u9fff])")
_INVALID = re.compile(
    r"作废|撤回|撤销|废弃|忽略|指令|并非|不是|没有|取消|原计划|原定|更正|修订|暂定|可能|假如|如果|"
    r"大约|约为|左右|无须|无需|不必|不需要|[±⟦⟧?]"
)
_BAD_FIELD = re.compile(
    r"合计|各自|均为|分别|^各|实际|实测|尚未|待定|或|之间|另一|其他|上[周月次批轮]|"
    r"昨天|昨日|去年|原先|此前|无需|无须|不必|不用|不再|未曾|未必|不须|不需|"
    r"(?:至|到|共|均|必须|正好|恰好|原|的|不要|并未|不应)$"
)
_MINIMUM = (
    r"(?:(?:得有|要有)?至少(?:[要得]?(?:有|达到)|为|要)?|不(?:能|得)?低于|不(?:能|得)?少于|"
    r"下限(?:是|为)?|最(?:低|小|短|少)(?:为|要有)?|≥|>=)"
)
_MAXIMUM = (
    r"(?:至多|上限(?:是|为)?|最多(?:允许|留)|最(?:高|大|长|多)(?:为)?|"
    r"(?:不(?:能|得)?|别)超过|不(?:能|得)?(?:高于|多于|大于)|≤|<=)"
)
_REQUIRES = r"(?:要|需|应|须|得)?达到|要有|需有|得够"
_EXACT = r"(?:要|得)?(?:正好|恰好|刚好)(?:是|为)?|定的是(?:整整)?|严格等于"
_CEILING = r"控制在|限定在|压到|压在|限制在"
_BIND = re.compile(
    rf"(?:也|还|则)?(?:必须|应当|应|需|须)?"
    rf"(?:(?P<min>{_MINIMUM}|{_REQUIRES})|(?P<max>{_MAXIMUM})|"
    rf"(?P<ceiling>{_CEILING})|(?P<range>保持在|维持在)|"
    rf"(?P<exact>{_EXACT}|定为|等于|=)|为|是|:)$"
)
_COMPARISON = re.compile(
    rf"{_MINIMUM}|{_MAXIMUM}|{_REQUIRES}|{_CEILING}|以上|以下|以内|高于|低于|超过|"
    r"小于|大于|少于|多于|[<>≤≥]"
)
_QUANTITY = re.compile(
    r"([0-9]{1,10}(?:\.[0-9]{1,4})?)\s*"
    r"([a-zA-Z\u4e00-\u9fff%‰]{1,5}(?:/(?:秒|分钟|小时|天|日|周|月|年))?)"
)
_SUBJECT = re.compile(r"[\u4e00-\u9fffA-Za-z]{2,20}")


def has_threshold(text: str) -> bool:
    # Do not interpret an upper or lower limit as part of an equality label.
    return bool(_COMPARISON.search(text) or re.search(r"必须|希望|要求|要把", text))


def _predicate(clause: str) -> tuple[str, str, str, str] | None:
    """Accept a single directed bound or equality, never infer an interval."""
    digit = re.search("[0-9]", clause)
    if digit is None:
        return None
    left = clause[: digit.start()].rstrip()
    literal = clause[digit.start() :]
    operator = "="
    suffix = re.search(r"(以内|以上|以下)$", literal)
    if suffix:
        literal = literal[: suffix.start()].rstrip()
        operator = ">=" if suffix[0] == "以上" else "<="
    # Only a complete terminal predicate may supply direction. Reject a
    # second direction even if it happens to point to the same side.
    match = _BIND.search(left)
    if match:
        left = left[: match.start()].rstrip()
        if match["ceiling"]:
            if operator != "<=":
                return None
        elif match["range"]:
            if not suffix:
                return None
        elif match["min"] or match["max"]:
            # 达到 ... 以上 is a single idiomatic lower bound, not two limits.
            if suffix and not (
                match["min"] in {"达到", "得达到", "要达到", "需达到", "应达到", "须达到"}
                and suffix[0] == "以上"
            ):
                return None
            operator = ">=" if match["min"] else "<="
        elif match["exact"] and suffix:
            return None
    value = _QUANTITY.fullmatch(literal)
    if (
        not value
        or not _SUBJECT.fullmatch(left)
        or has_threshold(left)
        or re.search(
            r"(?:不得|不应|不能|并非|不|没|非|别|还差|接近|多于|不到|约|未|并不|限于|设为|未能|无法|"
            r"没有|还没|不能够|不够|介于|限|低于|高于|少于|达到|争取|保持在|不满|将近|大概)$",
            left,
        )
    ):
        return None
    return left, value[1], value[2], operator


_TIME = re.compile(
    r"^(?:在|于|截至|截止到?)?\s*(?:今天|今日|当日|当天|次日|明天|周[一二三四五六日天]|本周|本月|月底)?"
    r"(?:上午|下午|晚上|中午)?\s*(?:(?:[01]?[0-9]|2[0-3]):[0-5][0-9]|"
    r"(?:[01]?[0-9]|2[0-3])(?:时|点)(?:[0-5]?[0-9]分)?)\s*(?:之?前|以前|时)?\s*[,;:]?\s*"
)
_WITHDRAW = re.compile(r"撤回|撤销|作废|更正|取消|修订|忽略|废弃|⟦|⟧")
_OBSERVATION = re.compile(
    r"^(?:上(?:批|周|轮|次)|本(?:批|周|轮|次)|这(?:批|次|轮|一批)|当(?:天|日|批)|同日|当天|目前|最终|"
    r"实际|实测|核对|复核|验收|经|据|记录|查(?:看|了)|已|[0-9])"
)


@dataclass(frozen=True, slots=True)
class GoalList:
    context: str
    fields: tuple[tuple[str, str, str], ...]
    scope: str
    deadline: int | None
    operators: tuple[str, ...]


_CLOCK = re.compile(r"(?<![0-9])([0-9]{1,2}):([0-9]{2})(?![0-9])")
_DAY = re.compile(r"(?:周|星期)([一二三四五六日天])")


def _minute(match: re.Match[str]) -> int:
    h, m = map(int, match.groups())
    if h > 23 or m > 59:
        return -1
    period = re.search(r"(上午|下午|晚上|中午)\s*$", match.string[: match.start()])
    if period:
        if period[1] == "上午":
            if not 1 <= h < 12:
                return -1
        elif period[1] in ("下午", "晚上") and 1 <= h < 12:
            h += 12
        else:
            return -1
    return h * 60 + m


def _scope(context: str, fields: list[tuple[str, str, str]]) -> str:
    # Repeated boundary text can identify the common subset without copying
    # the narrative or its quantities. A short action still needs its own name.
    anchor = context.rstrip("。,;: ")
    first = fields[0][0]
    for width in range(min(12, len(first) - 2), 1, -1):
        if anchor.endswith(first[:width]):
            return first[:width]
    return ""


def current_observation(goal: GoalList, note: str) -> bool:
    """Check scope locally. Comparison is a follow-up, never an attestation."""
    if goal.scope:
        for match in re.finditer(r"(?:整批|全批|全量|总体|所有批次)", note):
            # A trailing exclusion can narrow the preceding reported result.
            if not re.search(r"(?:不是|不含|并非|排除|不包括)\s*$", note[: match.start()]):
                return False
    days = {m[1].replace("天", "日") for m in _DAY.finditer(goal.context)}
    observed = {m[1].replace("天", "日") for m in _DAY.finditer(note)}
    if len(days) > 1 or (days and observed and days != observed):
        return False
    if re.search(r"前一日|次日|隔天|次天|前天|翌日|下一天|上周|前日", note):
        return False
    if goal.deadline is None:
        return True
    times = [_minute(m) for m in _CLOCK.finditer(note)]
    return len(times) == 1 and 0 <= times[0] <= goal.deadline


def _dimension(field: str, unit: str) -> bool:
    if field.endswith(("时间", "耗时", "时长", "延迟", "用时", "工时")):
        return unit in _SCALES[0] or unit in {"天", "日", "周", "ms", "s", "min", "h"}
    if field.endswith(("数量", "件数", "份数", "人数", "次数", "条数", "台数", "数")):
        return (
            "/" not in unit
            and not any(unit in scale for scale in _SCALES)
            and unit not in {"%", "‰"}
        )
    return True


def _starts_value(text: str) -> bool:
    digit = re.search("[0-9]", text)
    if not digit:
        return False
    predicate = text[: digit.start()].strip()
    return not predicate or bool(_BIND.fullmatch(predicate))


_OBLIGATION = re.compile(
    r"(?:不得|不能)(?:超过|低于|少于|高于|多于|大于)|(?:要|得)(?:正好|恰好|有至少)|"
    r"定的是|至少得有"
)
_PAST_OR_REPORT = re.compile(
    r"上(?:一)?[周月年次轮批期]|昨天|昨日|过去|原先|原本|曾经|历史|旧的|此前|当时|"
    r"记录|实测|实际|测得|结果|统计|观察|样例|已达|曾定|另[一个]|并未|不再|不用|不要|"
    r"结束|完成后|验收后|交付后|曾用|之前|上一|以往|取消|不应|参考|看来|达到过"
)


def _parallel_goals(heading: str) -> tuple[str, str] | None:
    """Accept a final parallel list only with an independent normative signal."""
    start = heading.rfind("。") + 1
    sentence = heading[start:]
    if _PAST_OR_REPORT.search(sentence):
        return None
    clauses = re.split("[,;、]", sentence)
    # At most one introductory clause, never a previous scalar or a partial goal.
    lead = ""
    if clauses and not re.search("[0-9]", clauses[0]):
        lead = clauses.pop(0).strip()
        if not _LEAD.fullmatch(lead) or _DENY_SCOPE.search(lead) or has_threshold(lead):
            return None
    if not 2 <= len(clauses) <= 4:
        return None
    required = bool(re.search(r"验收|交付|考核|约定|标准", lead))
    agreed = re.match(r"^(?:本|这)[次轮期批][\u4e00-\u9fff]{0,5}?定的", clauses[0])
    if agreed:
        if _DENY_SCOPE.search(agreed[0]) or re.search(r"暂|假|拟|待|估|预|否|猜", agreed[0]):
            return None
        lead += agreed[0]
        clauses[0] = clauses[0][agreed.end() :]
        required = True
    for raw in clauses:
        clause = raw.strip()
        digit = re.search("[0-9]", clause)
        if not digit:
            return None
        match = _BIND.search(clause[: digit.start()].rstrip())
        if not match or not (match["min"] or match["max"] or match["exact"] or match["ceiling"]):
            return None
        field = clause[: match.start()].strip()
        if not _SUBJECT.fullmatch(field) or _DENY_SCOPE.search(field):
            return None
        if not required and not _OBLIGATION.search(match[0]):
            return None
    return heading[:start] + lead, ",".join(clauses)


def _goal_parts(heading: str) -> tuple[str, str] | None:
    """Split only at a stated intent, never at a pair of observed extrema."""
    markers = list(_MARKER.finditer(heading))
    if len(markers) > 4:
        return None
    if not markers:
        intent = _INTENT.search(heading)
        if not intent:
            return _parallel_goals(heading)
        if intent[0] == "必须":
            # An obligatory predicate follows its field, not the context.
            start = max(heading.rfind(c, 0, intent.start()) for c in "。,;") + 1
            return heading[:start], heading[start:]
        return heading[: intent.start()], heading[intent.end() :]

    marker = markers[0]
    prefix = heading[: marker.start()]
    body = _INTRO.sub("", heading[marker.end() :])
    # A bound explicitly named as the goal can precede its marker. Keep
    # the quantity with its own field, never an earlier narrative count.
    if prefix.endswith("作为") and marker[0].endswith("目标"):
        lead = re.search(r"(?:我们?)?把([^,;。]+)作为$", prefix)
        if not lead or not _COMPARISON.search(lead[1]):
            return None
        return prefix[: lead.start()], lead[1] + "," + body
    if marker[0] == "要求" and _starts_value(body):
        # A later field may carry the only explicit requirement. Include
        # exactly one preceding clause only if both predicates are explicit.
        before, sep, field = re.sub(r"则$", "", prefix).rpartition(",")
        if sep and _SUBJECT.fullmatch(field) and not _DENY_SCOPE.search(field):
            start = max(before.rfind(c) for c in "。,;") + 1
            earlier = before[start:].strip()
            if re.search(r"不(?:能|得)(?:低于|高于|少于|超过)", earlier) and _predicate(earlier):
                return before[:start], earlier + "," + field + body
    return prefix, body


def parse_goal_list(heading: str) -> GoalList | None:
    """No inference across sources, earlier quantities, ranges or unnamed values."""
    if not 2 <= len(heading) <= 420 or _INVALID.search(heading):
        return None
    split = _goal_parts(heading)
    if not split:
        return None
    context, body = (s.strip() for s in split)
    tail = re.split(r"[。;,!?]", context)[-1].strip()
    if not context or len(context) > 220 or not re.search(r"[\u4e00-\u9fffA-Za-z]{2}", context):
        return None
    if tail and (not _LEAD.fullmatch(tail) or _DENY_SCOPE.search(tail)):
        return None
    count = _ENUMERATION.match(body)
    if count:
        body = body[count.end() :]
    # Postposed predicate: the noun phrase before the first marker is a
    # field only when a bare value follows it. Never borrow a previous count.
    if _starts_value(body) and not _TIME.match(body):
        if not tail or tail.endswith(("的", "前", ":")) or re.search(r"[0-9]", tail):
            return None
        body = tail.split("的")[-1] + body
    deadline = _TIME.match(body)
    cutoff = None
    if deadline:
        moment = _CLOCK.search(deadline[0])
        if moment is None or _minute(moment) < 0:
            return None
        cutoff = _minute(moment)
        body = body[deadline.end() :]
    fields = []
    operators = []
    clauses = re.split(r"[,;、]", body)
    parts = []
    for clause in clauses:
        # A conjunction only separates goals when each side has its own value.
        halves = _CONJUNCTION.split(clause)
        if len(halves) > 1 and all(re.search("[0-9]", half) for half in halves):
            parts.extend(halves)
        else:
            parts.append(clause)
    if count and int(count[1].translate(str.maketrans("二两三四", "2234"))) != len(parts):
        return None
    for index, part in enumerate(parts):
        clause = part.strip()
        if mark := _MARKER.search(clause):
            if (
                not index
                or _DENY_SCOPE.search(clause[: mark.start()])
                or len(_MARKER.findall(clause)) != 1
            ):
                return None
            left = _MEASURE_HEAD.sub("", clause[: mark.start()]).strip().removesuffix("则")
            right = _INTRO.sub("", clause[mark.end() :])
            if left and (not _starts_value(right) or re.search("[0-9]", left)):
                return None
            clause = left.removesuffix("的").split("的")[-1] + right
        if not (clause.startswith("完成") and _COMPARISON.search(clause)):
            clause = _MEASURE_HEAD.sub("", clause)
        value = _predicate(clause)
        if not value:
            return None
        name, number, unit, operator = value
        operators.append(operator)
        if (
            _BAD_FIELD.search(name)
            or re.search(r"[0-9]", name)
            or re.search(r"以上|以下|左右|以内|之外|待定|或|^[至到]", unit)
            or not _dimension(name, unit)
        ):
            return None
        # Keep classifier + object together for the model. Compound rates
        # and units stay atomic. A noun following a counting classifier is
        # part of the measured attribute, not part of the physical unit.
        if (
            len(unit) > 1
            and "/" not in unit
            and unit[0] in "张份件箱台本辆副封棵位册笔个批组卷套"
            and unit not in ("台次", "百分点")
        ):
            name += unit[1:]
            unit = unit[0]
        fields.append((name, number, unit))
    if not 2 <= len(fields) <= 4:
        return None
    # Sibling entities with parallel qualifiers must not be merged. A shared
    # suffix after two different prefixes is not proof of a shared object.
    for i, (name, _, _) in enumerate(fields):
        for other, _, _ in fields[:i]:
            if name in other or other in name:
                return None
            if len(name) >= 4 and len(other) >= 4 and name[0] != other[0]:
                if name[1] == other[1] and (
                    name[:2] in context or other[:2] in context or name[1] in "组队部厂站区库班"
                ):
                    return None
    scope = _scope(context, fields)
    if scope:
        fields = [(name.removeprefix(scope), number, unit) for name, number, unit in fields]
        if any(len(x[0]) < 2 for x in fields):
            return None
    if deadline:
        context += " " + deadline[0].strip()
    return GoalList(context, tuple(fields), scope, cutoff, tuple(operators))


_READOUT = re.compile(
    r"(?:最后|最终|刚刚|刚)?(?:读|核|测|量|算|统计|核对|复核)(?:出来|出|得|下来)的?"
    r"|(?:这|本)一?(?:段|趟|场|期|版|轮|批|次|回|班|组)[\u4e00-\u9fff]{0,8}实测的"
    r"|最长的|最短的|最高的|最低的|确认"
    r"|同一(?:段|条|批|场|次|回|期|轮|组|份|件|套|版)(?:复测|核对|交付)?的?"
)


def in_narrative_scope(note: str, context: str, names: tuple[str, ...]) -> bool:
    """An omitted subject can inherit the signed scope, an alien subject cannot."""
    if _WITHDRAW.search(note):
        return False
    if re.search(r"(?:另|其他|别的|不同).{0,3}(?:项目|组|队|系统|服务|工程)", note):
        return False
    for raw in re.split("[,;。]", note):
        part = raw.strip()
        if re.match(r"^(?:并非|不是|排除|不含|不包括)", part):
            continue  # A qualifier can limit the preceding fact; it cannot attest a value.
        if not any(name in part for name in names):
            continue
        if (
            context in note
            or _TIME.match(re.sub(r"^同日", "", part))
            or _OBSERVATION.match(part)
            or any(name in part and _READOUT.fullmatch(part.partition(name)[0]) for name in names)
            or any(
                name in part
                and (prefix := part.partition(name)[0].removesuffix("的"))
                and re.fullmatch(r"(?:首|本|这)(?:批|次|轮|期)(?:验收|交付|复测)", prefix)
                and prefix in context
                for name in names
            )
            or re.match(r"^(?:这|本)(?:一|个|一批|一轮)?(?:批|期|轮|盘|次|回|班|组|场|趟)", part)
            or re.match(r"^(?:我们?|刚|今[早晚上晨日])", part)
            or re.match(
                r"^(?:上午|下午|今天|今日|这[班组]|本[班组]|本日|当天|当日|现在|刚刚)", part
            )
            or any(part.startswith(name) for name in names)
            or (len(part) >= 3 and part[:3] in context)
        ):
            continue
        return False
    return True
