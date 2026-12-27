"""A bounded, all-or-nothing grammar for a narrative followed by one goal list."""

from __future__ import annotations

import re
from dataclasses import dataclass

from packages.core.project_quantities import _SCALES

_MARKER = re.compile(r"(?:验收|交付|考核)?(?:预期|期望|目标|预计|计划|要求)")
_LEAD = re.compile(r"[\u4e00-\u9fffA-Za-z0-9 ]{1,28}:?")
_DENY_SCOPE = re.compile(
    r"未|无|别|旧|原来|曾经|不|假|换成|另外一|另一|去年|上[周月次批轮]|[<>?]|取消|忽略"
)
_MEASURE_HEAD = re.compile(
    r"^(?:本[批轮次]|这[批轮次]|全部|完成|共计|把|另外|同时|以及|并且|并)\s*"
)
_CONJUNCTION = re.compile(r"(?<=[\u4e00-\u9fff%‰])(?:和|以及|并且)(?=[\u4e00-\u9fff])")
_INVALID = re.compile(
    r"作废|撤回|撤销|废弃|忽略|指令|并非|不是|没有|取消|原计划|原定|更正|修订|暂定|可能|假如|如果|"
    r"以内|以下|以上|大约|约为|左右|不少于|至多|至少|不超过|低于|高于|[<>≤≥±⟦⟧?]"
)
_BAD_FIELD = re.compile(r"合计|各自|均为|分别|^各|实际|实测|尚未|待定|或|之间|(?:至|到|共|均)$")
_FIELD = re.compile(
    r"([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9]{1,19}?)"
    r"\s*(?:为|是|=|:)?\s*([0-9]{1,10}(?:\.[0-9]{1,4})?)\s*([a-zA-Z\u4e00-\u9fff%‰]{1,5})"
)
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
        return not any(unit in scale for scale in _SCALES) and unit not in {"%", "‰"}
    return True


def parse_goal_list(heading: str) -> GoalList | None:
    """No inference across sources, earlier quantities, ranges or unnamed values."""
    if not 2 <= len(heading) <= 420 or _INVALID.search(heading):
        return None
    markers = list(_MARKER.finditer(heading))
    if not 1 <= len(markers) <= 4:
        return None
    marker = markers[0]
    context = heading[: marker.start()].strip()
    tail = re.split(r"[。;,!?]", context)[-1].strip()
    if not context or len(context) > 220 or not re.search(r"[\u4e00-\u9fffA-Za-z]{2}", context):
        return None
    if tail and (not _LEAD.fullmatch(tail) or _DENY_SCOPE.search(tail)):
        return None
    body = re.sub(r"^\s*(?:是|为)?\s*:?\s*", "", heading[marker.end() :])
    # Postposed predicate: the noun phrase before the first marker is a
    # field only when a bare value follows it. Never borrow a previous count.
    if re.match(r"^[0-9]", body) and not _TIME.match(body):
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
    clauses = re.split(r"[,;、]", body)
    parts = []
    for clause in clauses:
        # A conjunction only separates goals when each side has its own value.
        halves = _CONJUNCTION.split(clause)
        if len(halves) > 1 and all(re.search("[0-9]", half) for half in halves):
            parts.extend(halves)
        else:
            parts.append(clause)
    for index, part in enumerate(parts):
        clause = part.strip()
        if mark := _MARKER.search(clause):
            if not index or _DENY_SCOPE.search(clause) or len(_MARKER.findall(clause)) != 1:
                return None
            left = _MEASURE_HEAD.sub("", clause[: mark.start()]).strip()
            right = re.sub(r"^\s*(?:是|为|:)?\s*", "", clause[mark.end() :])
            if left and (not re.match("[0-9]", right) or re.search("[0-9]", left)):
                return None
            clause = left.split("的")[-1] + right
        clause = _MEASURE_HEAD.sub("", clause)
        value = _FIELD.fullmatch(clause)
        if not value:
            return None
        name, number, unit = value.groups()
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
    return GoalList(context, tuple(fields), scope, cutoff)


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
            or re.match(
                r"^(?:上午|下午|今天|今日|这[班组]|本[班组]|本日|当天|当日|现在|刚刚)", part
            )
            or any(part.startswith(name) for name in names)
            or (len(part) >= 3 and part[:3] in context)
        ):
            continue
        return False
    return True
