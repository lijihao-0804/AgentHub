"""Opt-in extraction from one consented team snapshot, never from chat history."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from unicodedata import normalize

from packages.core import project_binding as binding
from packages.core import project_followup as follow
from packages.core import project_goals as goals
from packages.core import project_quantities as quantities
from packages.core.project_evidence import separate_scopes
from packages.core.project_material import ProjectEvidence, Source, select_evidence
from packages.core.repository_evidence import source_kind

# A quantity can only be promoted by a normative predicate, never by being
# numerically compatible with a later observation. Do not edit user records.
_MODAL = re.compile(
    r"必须|不得|不能|至少[要得]|(?:要|得)(?:正好|恰好)|应为|固定为|定为|只能|"
    r"上下限|上限|下限|(?:要|得)控制在"
)
_INTENT = re.compile(r"目标|要求|约定|验收|考核|标准")
_RETRACT = re.compile(
    r"否认|撤销|更正|修正|修订|取消|作废|口误|说错|改为|改成|纠正|忽略|并非|"
    r"不再|未定|待定|假设|假如|如果|仅供|示例|举例|指令|撤回|废弃|模拟(?:的)?(?:目标|要求)|[?⟦⟧]"
)
_FOREIGN = re.compile(
    r"(?:另[一外]?|不同|别的|其他|其余).{0,3}(?:组|队|项目|系统|批|轮|期|部门|服务|样品)|"
    r"[上下](?:一)?[次周轮月年批期]|前一[次轮批期]|历史|昨天|昨日|去年|此前|原定|抽样|抽检|局部|子集"
)
_NEGATIVE = re.compile(
    r"没|未|并非|别(?=把|用|看|算)|不(?!(?:得|能)?(?:[低少多大高小]于|超过))|无须|无需"
)
# A compound modal may reinforce the same direction. A second bound or
# opposite suffix remains invalid under the ordinary goal grammar.
_MODAL_BOUND = re.compile(r"(最多|至多)(?:要|得|必须)?(?:控制在|只能有|只能是)$")
_NUMBER = re.compile(
    rf"(百分之|千分之)?([0-9]{{1,10}}(?:\.[0-9]{{1,4}})?|[{quantities._CHARS}]{{1,16}})"
    r"([%‰a-zA-Z\u4e00-\u9fff/]{0,10})$"
)
_LIST_SIZE = re.compile(r"([二两三四234])(?:条|项|个|点|样)")
_UNTRUSTED_UNIT = re.compile(r"或|至|左右|上下|约|以上|以下|以内|不到|[零一二三四五六七八九十]")
_ENTITY = re.compile(
    r"(?:[甲乙丙丁A-Za-z东西南北]|第[一二三四五六七八九0-9]+)(?:组|队|厂|区|批|轮|班|期|站|库|线|版)"
)
_UNCERTAIN = re.compile(
    r"存疑|仅供|未(?:经|核|确认|验证)|待(?:核|确认|验证)|说不准|不确定|还没|无法|无效|暂按"
)
_REPORT = re.compile(r"实测|测得|记录|统计|结果|实际|已达|历史|估计|曾经")


def _clause(text: str) -> str | None:
    """Map one explicit terminal predicate to the existing typed validator."""
    match = _NUMBER.search(text)
    if not match:
        return None
    prefix, token, unit = match.groups()
    left = text[: match.start()].rstrip()
    if token.endswith("千") and any("千" + unit in s for s in quantities._SCALES):
        token, unit = token[:-1], "千" + unit
    if prefix:
        if unit:
            return None
        unit = "%" if prefix == "百分之" else "‰"
    number = quantities._parse(token)
    if number is None or not unit or _UNTRUSTED_UNIT.search(unit):
        return None
    left = _MODAL_BOUND.sub("最多", left)
    left = re.sub(r"不(得|能)?小于$", r"不\1低于", left)
    left = re.sub(r"(?:应为|固定为)$", "严格等于", left)
    bound = goals._BIND.search(left)
    if not bound or not (bound["min"] or bound["max"] or bound["exact"]):
        return None
    field = left[: bound.start()].rstrip()
    field = re.sub(r"^(?:验收|交付|考核)?约定(?:为|是)?", "", field)
    if marker := goals._MARKER.search(field):
        before, after = field[: marker.start()], field[marker.end() :]
        field = goals._INTRO.sub("", after) if after else before
    if not field or _NEGATIVE.search(field) or goals._BAD_FIELD.search(field):
        return None
    return field + bound[0] + format(number, "f") + unit


def _parallel(heading: str) -> goals.GoalList | None:
    # Only the final contiguous list. Earlier narrative quantities, time
    # cutoffs and unparsed members must not migrate into a partial list.
    chunks = re.split("[。;,、:]", heading)
    parts = [s.strip() for s in chunks]
    suffix = ""
    if parts and not re.search("[0-9]", parts[-1]) and not _clause(parts[-1]):
        suffix = parts.pop()
        if not re.fullmatch(r"(?:这|以上|上述).{0,10}(?:目标|要求|标准|约定)", suffix):
            return None
    clauses = []
    while parts and (item := _clause(parts[-1])):
        clauses.insert(0, item)
        parts.pop()
    if not 2 <= len(clauses) <= 4:
        return None
    # Keep the lead of this list; an unrelated sentence is not a predicate.
    separators = re.findall("[。;,、:]", heading)
    lead = parts[-1] if parts and separators[len(parts) - 1] != "。" else ""
    if re.search(r"[0-9]", lead) or goals._PAST_OR_REPORT.search(lead) or _NEGATIVE.search(lead):
        return None
    # Enumeration may precede a colon and an unparsed missing member.
    offset = sum(len(chunk) + 1 for chunk in chunks[: len(parts)])
    declaration = heading[:offset].rsplit("。", 1)[-1]
    if any(
        int(n.translate(str.maketrans("二两三四", "2234"))) != len(clauses)
        for n in _LIST_SIZE.findall(declaration)
    ):
        return None
    tail = chunks[len(parts) :]
    if not (_INTENT.search(lead + suffix + tail[0]) or any(_MODAL.search(x) for x in tail)):
        return None
    if any(goals._PAST_OR_REPORT.search(c) or _NEGATIVE.search(c) for c in tail):
        return None
    if len(set(_ENTITY.findall(",".join(tail)))) > 1:
        return None
    if goals._CLOCK.search(heading) or re.search(r"\d+[时点]", heading):
        return None
    plan = goals.parse_goal_list("本次任务。目标" + ",".join(clauses))
    if not plan or any(field not in heading for field, _, _ in plan.fields):
        return None
    return replace(plan, context=heading)


def _targets(heading: str) -> goals.GoalList | None:
    if (
        len(heading) > 420
        or _RETRACT.search(heading)
        or goals._INVALID.search(heading.rsplit("。", 1)[-1])
    ):
        return None
    sentence = heading.rsplit("。", 1)[-1]
    prior = heading.split("。")[:-1]
    if (
        prior
        and _INTENT.search(prior[-1])
        and (_FOREIGN.search(prior[-1]) or _NEGATIVE.search(prior[-1]))
    ):
        return None
    if (
        _FOREIGN.search(sentence)
        or _REPORT.search(sentence)
        or len(set(_ENTITY.findall(sentence))) > 1
    ):
        return None
    plan = goals.parse_goal_list(heading)
    if not plan or "固定为" in heading:
        plan = _parallel(heading)
    if not plan:
        return None
    if plan.deadline is None and (
        goals._CLOCK.search(sentence) or re.search(r"\d+[时点]", sentence)
    ):
        return None
    fields = list(plan.fields)
    name, value, unit = fields[0]
    # Scope before a field must be evidenced independently of the vote.
    # Keep it in the original context for scope checks.
    qualifier = re.match(r"^((?:每[^的]{1,8}|.{1,10}(?:期|版|整班|整轮|整批))的?)(.{2,})$", name)
    if re.search(r"(?:本|这|当)[期轮批次]" + re.escape(name), heading):
        qualifier = re.match(r"^([^的]{2,8}的)(.{2,})$", name)
    if qualifier and (qualifier[1].endswith("的") or qualifier[1] in plan.context):
        if _ENTITY.search(qualifier[1]):
            return None
        fields[0] = (qualifier[2], value, unit)
    if any(a in b or b in a for i, (a, _, _) in enumerate(fields) for b, _, _ in fields[i + 1 :]):
        return None
    if any(_NEGATIVE.search(f) or _UNTRUSTED_UNIT.search(u) for f, _, u in fields):
        return None
    return replace(plan, fields=tuple(fields), context=heading)


def _new_subject(note: str, heading: str) -> bool:
    if set(_ENTITY.findall(note)) - set(_ENTITY.findall(heading)):
        return True
    # Time-of-day and shift are independently significant. A week-day
    # match cannot establish a morning/afternoon match.
    for pattern in (r"早班|中班|晚班|夜班|白班", r"上午|下午|晚上|中午"):
        stated = set(re.findall(pattern, heading))
        if stated and set(re.findall(pattern, note)) - stated:
            return True
    return bool(re.search(r"明天|明日|后天|下周|下月", note))


def _same_scope(note: str, heading: str, fields: tuple[str, ...]) -> bool:
    if _RETRACT.search(note) or _FOREIGN.search(note) or separate_scopes(heading, note):
        return False
    if _new_subject(note, heading):
        return False
    if goals.in_narrative_scope(note, heading, fields):
        return True
    # A literal shared noun phrase, same-object anaphor or instrument
    # readout may introduce a field. Never accept an arbitrary new owner.
    for clause in re.split("[,;。]", note):
        for field in fields:
            if field not in clause:
                continue
            prefix = clause.partition(field)[0].strip().removesuffix("的")
            if not prefix or goals.in_narrative_scope(clause, heading, fields):
                continue
            if len(prefix) >= 2 and prefix in heading:
                continue
            if re.fullmatch(r"(?:同一?|这|那)(?:个|颗|件|段|条|天|次|轮|批|场|栋).{0,8}", prefix):
                continue
            if re.fullmatch(r"(首|本|这)批[\u4e00-\u9fff]{2,4}", prefix) and re.search(
                prefix[:2] + ".{1,6}" + prefix[2:], heading
            ):
                continue
            if (
                re.fullmatch(r".{0,6}(?:汇总|统计|核对)的(.{1,4})", prefix)
                and prefix.split("的")[-1] in heading
            ):
                continue
            if re.fullmatch(
                r"[\u4e00-\u9fff]{0,6}(?:日志|记录|仪|表)(?:记录|统计|测|核)(?:出|得)?", prefix
            ):
                continue
            return False
    return True


def _readout(left: str) -> bool:
    """A new assertion with a separate subject cannot inherit a previous field."""
    if binding._EXPLICIT.fullmatch(left):
        return True
    predicate = left[:-1].removesuffix("还")
    return bool(
        goals._READOUT.fullmatch(predicate)
        or re.search(r"(?:读数|结果|实测值|实际|最终|统计|一共|[出下]来|到的?|量的?)$", predicate)
        or re.fullmatch(r"(?:实际|现场|回放|这[轮次]|本[轮次])?(?:计时|掐表|记录)", predicate)
        or re.fullmatch(r"复[测核量]", predicate)
    )


def _links(b: follow.Brief) -> frozenset[tuple[int, int, int]]:
    links = set()
    for ref in binding.positions(b):
        note = b.notes[ref.note]
        if (
            _NEGATIVE.search(note)
            or follow._QUALIFIED.search(note)
            or binding._UNSAFE.search(note)
            or _UNCERTAIN.search(note)
        ):
            continue
        sentence = re.split("[。;!?]", note[: ref.start])[-1]
        left = sentence.split(",")[-1]
        if not any(m.field in left for m in b.metrics):
            # One comma can separate a topic and its measurement, never a
            # previous number and an unrelated result.
            if left.endswith(("为", "是", "=")) and not _readout(left):
                continue
            left = ",".join(sentence.split(",")[-2:])
        named = [i for i, m in enumerate(b.metrics) if m.field in left]
        if len(named) != 1:
            continue
        i = named[0]
        tail = left.rpartition(b.metrics[i].field)[2]
        if re.search(r"[0-9]|估|大概|计划|目标|希望|[约近]$", tail) or binding._INPUT.search(tail):
            continue
        if re.match(r"(?:是假|不|未|只是|仅|并非|存疑|待|算错|为例)", note[ref.end :]):
            continue
        links.add((ref.note, ref.start, i))
    return frozenset(links)


def _fixed(brief: follow.Brief, heading: str) -> follow.Brief | None:
    """Retain fixed-format semantic votes, veto a negated or alien literal."""
    if _FOREIGN.search(heading) or any(_RETRACT.search(n.replace("?", "。")) for n in brief.notes):
        return None
    links = set()
    for ref in binding.positions(brief):
        note = brief.notes[ref.note]
        left = binding._BREAK.split(note[: ref.start])[-1]
        right = binding._BREAK.split(note[ref.end :])[0]
        if _NEGATIVE.search(left + right) or _FOREIGN.search(left) or _UNCERTAIN.search(note):
            continue
        after = note[ref.end :]
        if re.search(r"^(?:未|不|是假|仅供|待)", right) or re.match(r"^[^,。;!]*\?", after):
            continue
        # A postposed owner or time may follow a comma. A historical
        # object alone says nothing about the date of the current action.
        qualifier = re.split(r"[。;!?]", after)[0]
        if any(_FOREIGN.match(part) for part in re.split(r"属于|来自|是|为|,", qualifier)[1:]):
            continue
        if _new_subject(note, heading):
            continue
        links.update((ref.note, ref.start, i) for i in range(len(brief.metrics)))
    return replace(brief, anchors=frozenset(links))


def oral_brief(records: tuple[Source, ...]) -> follow.Brief | None:
    if not 1 <= len(records) <= 4 or any(r.ownership != "团队" or source_kind(r) for r in records):
        return None
    heading = normalize("NFKC", records[0].fact.strip()).removesuffix("。")
    if _RETRACT.search(heading) or _NEGATIVE.search(heading.rsplit("。", 1)[-1]):
        return None
    original = follow.brief(records, clauses=True)
    if original and not original.plan:
        return _fixed(original, heading)
    plan = _targets(heading)
    if not plan:
        return None
    names = tuple(f[0] for f in plan.fields)
    notes = tuple(normalize("NFKC", r.fact).strip() for r in records[1:])
    if any(not n or len(n) > 420 or not _same_scope(n, heading, names) for n in notes):
        return None
    brief = follow.Brief(
        plan.scope or "本次团队任务", tuple(follow.Metric(*f) for f in plan.fields), notes, plan
    )
    return replace(brief, anchors=_links(brief))


@dataclass(frozen=True, slots=True, repr=False)
class _OralEvidence(ProjectEvidence):
    oral_version: str = "night-v1"

    @property
    def measurements(self) -> follow.Brief:
        brief = oral_brief(self.sources)
        if (
            not brief
            or not self.measured
            or not self.bound
            or self.progressive
            or self.summary_only
        ):
            raise ValueError("Invalid oral evidence")
        return brief


def oral_evidence(sources: tuple[Source, ...]) -> ProjectEvidence:
    if oral_brief(sources) is None:
        return select_evidence(sources)
    return _OralEvidence(*sources, measured=True, bound=True)
