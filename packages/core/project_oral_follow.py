"""Offline C2 preflight for one ALREADY authorized signed team snapshot.

Never call before the existing Coach grant and request-identity checks. No
state, provider, default setting or public route. None alone delegates to C.
A Review is terminal for this local preflight. Only its question is public.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from unicodedata import normalize

from packages.core import project_goals as goals
from packages.core import project_oral as oral
from packages.core import project_quantities as quantities
from packages.core.project_material import PROJECT_REQUEST, Source, parse_material
from packages.core.project_spans import spans
from packages.core.repository_evidence import source_kind


@dataclass(frozen=True, slots=True, repr=False)
class Reading:
    field: str
    value: Decimal
    unit: str
    label: str
    start: int
    end: int


@dataclass(frozen=True, slots=True, repr=False)
class Scope:
    subject: str
    population: str
    version: str
    unit: str
    label: str
    total: int | None = None
    subset: int | None = None
    cutoff: int | None = None
    checked: int | None = None
    counted_object: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class Review:
    action: str
    question: str
    scope: Scope | None = None
    # Local provenance. Never emit values, labels or source prose to the user.
    readings: tuple[Reading, ...] = ()
    hypothetical: tuple[str, ...] = ()
    index: int | None = None
    superseded: tuple[str, int, int] | None = None

    @property
    def confirmed(self) -> bool:
        return False


_PENDING = Review("pending", "待核实：哪份原始记录能确认同一对象、批次、版本和最终实测？")
_DENY = Review("deny", "")
_SAMPLE = re.compile(r"抽[查检样]|抽取(?:了)?其中|其中抽取|样本|子集")
_CHANGE = re.compile(
    r"更正|纠正|修正|修订|改口|改为|改成|[说写报记填算]错|有误|口误|错了|更改|作废|撤[回销]|"
    r"不作数|不对|无效|以.{0,12}为准|不是.{0,30}而是|有变|重报|变更|撤掉|订正|勘误"
)
_VERSION = re.compile(r"(?i)(?:v[0-9]+(?:[.][0-9]+)*|第[一二三四五六七八九0-9]+版)")
# A single atomic count unit. No implicit conversion between populations.
_COUNT = r"[0-9零〇一二两三四五六七八九十百千万]{1,10}"
_UNIT = r"(?![零〇一二两三四五六七八九十百千万点亿])[\u4e00-\u9fff]"
_ROUND = r"(?:本|这)(?:一)?(?:轮|批|次)"
_PERIOD = r"上午|下午|中午|晚上"
_TIME = (
    rf"(?P<period>{_PERIOD})?(?P<hour>{_COUNT})"
    rf"(?:[点时](?:(?P<minute>{_COUNT})分)?|:(?P<mm>[0-9]{{2}}))"
)
_TOTAL = re.compile(
    rf"(?P<period>{_PERIOD})?(?:本批|这批)?(?:一共|总共|合计|共|总量为)"
    rf"(?:[\u4e00-\u9fff]{{1,4}}了)?\s*(?P<n>{_COUNT})\s*(?P<unit>{_UNIT})"
    r"(?P<object>[\u4e00-\u9fff]{0,6})"
)
_SUBSET = re.compile(
    rf"(?P<lead>其中)?(?P<method>抽[查检样取])(?:了)?(?(lead)|其中)\s*(?P<n>{_COUNT})\s*(?P<unit>{_UNIT})"
    r"(?P<object>[\u4e00-\u9fff]{0,6})"
)
_BOUND = re.compile(
    rf"(?:约好|约定|(?:验收)?要求|目标)(?:是|为)?(?P<by>截至)?{_TIME}(?(by)|(?:之)?前)[,;:]?(?P<body>.+)"
)
_BLOCK = re.compile(
    r"未|否认|没有|并非|不再|推测|原定|原来|可能|预计|如果|假设|撤回|无须|取消|"
    r"其他|另外|另一|别的|部分|仅限|之外|大约|左右|示例|模拟|临时|待定|旧版|原版|[?⟦⟧]"
)
_ORDINAL = "一二三四"


def _number(token: str) -> int:
    value = quantities._parse(token)
    if value is None or not 0 <= value < 10**10:
        raise ValueError
    return int(value)


def _minute(match: re.Match, default_period: str) -> int:
    period = match["period"] or default_period
    hour = _number(match["hour"])
    minute = _number(match["minute"] or match["mm"] or "0")
    if minute >= 60 or hour > 23:
        raise ValueError
    if period:
        if period == "上午" and 1 <= hour < 12:
            pass
        elif period in ("下午", "晚上") and 1 <= hour < 12:
            hour += 12
        else:
            raise ValueError
    return hour * 60 + minute


def _identity(text: str) -> tuple[str, str]:
    v = _VERSION.search(text)
    if v and v.end() != len(text):
        raise ValueError
    subject = text[: v.start()].strip() if v else text
    if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,24}", subject):
        raise ValueError
    if re.search(r"版|曾|非本人|不|没|或|其他|撤|忽略|[上下]轮", subject):
        raise ValueError
    return subject, v[0] if v else ""


def _context(text: str, subject: str, version: str) -> str:
    # A named version must recur verbatim. No prefix matching V1 to V10.
    if text.startswith(subject):
        text = text[len(subject) :].lstrip()
    if version:
        m = _VERSION.match(text)
        if not m or m[0] != version:
            raise ValueError
        text = text[m.end() :].lstrip()
    return text


def _metrics(body: str) -> tuple[tuple[str, str, str, str], ...]:
    out = []
    for part in re.split("[,;、]", body):
        p = part.strip()
        m = goals._predicate(p)
        if not m:
            raise ValueError
        field, value, unit, op = m
        # Do not infer equality from an unmarked quantity.
        if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,16}", field):
            raise ValueError
        if (
            not re.fullmatch(_UNIT, unit)
            or not field.endswith("数")
            or not goals._dimension(field, unit)
            or goals._BAD_FIELD.search(field)
            or oral._NEGATIVE.search(field)
            or _SAMPLE.search(field)
            or _CHANGE.search(field)
            or oral._ENTITY.search(field)
            or re.search("全量|总体|总量|全批|整批|版本|其他|或", field)
            or not re.fullmatch("[0-9]+", value)
            or not goals._BIND.fullmatch(p[len(field) : p.index(value)].strip())
        ):
            raise ValueError
        if any(field in f or f in field for f, *_ in out):
            raise ValueError
        out.append(m)
    if not 2 <= len(out) <= 4 or len({m[2] for m in out}) != 1:
        raise ValueError
    return tuple(out)


def _read(fact: str, label: str, fragment: str, field: str, unit: str) -> Reading:
    match = re.fullmatch(
        re.escape(field) + rf"(?:实际|实测|最终|核实)(?:是|为|:|=)?\s*(?P<n>{_COUNT}\s*{unit})",
        fragment,
    )
    if not match or fact.count(fragment) != 1:
        raise ValueError
    hits = spans(fragment, unit)
    if len(hits) != 1 or (hits[0].start, hits[0].end) != match.span("n"):
        raise ValueError
    offset = fact.index(fragment)
    return Reading(field, hits[0].value, unit, label, offset + hits[0].start, offset + hits[0].end)


def _rows(text: str, label: str, body: str, metrics: tuple) -> tuple[Reading, ...]:
    parts = [p.strip() for p in re.split("[,;、]", body)]
    if len(parts) != len(metrics):
        raise ValueError
    result = []
    for f, _, u, _ in metrics:
        matching = [p for p in parts if p.startswith(f)]
        if len(matching) != 1:
            raise ValueError
        result.append(_read(text, label, matching[0], f, u))
    return tuple(result)


def _hypothesis(metrics: tuple, readings: tuple[Reading, ...]) -> tuple[str, ...]:
    result = []
    for (f, target, unit, op), r in zip(metrics, readings, strict=True):
        if f != r.field or unit != r.unit:
            raise ValueError
        goal = Decimal(target)
        within = {"=": r.value == goal, "<=": r.value <= goal, ">=": r.value >= goal}[op]
        result.append("within" if within else "outside")
    return tuple(result)


def _sample(facts: tuple[str, ...], sources: tuple[Source, ...]) -> Review:
    head, note = facts
    background, contract = head.split("。")
    topic, amount, cohort = background.split(",")
    subject, version = _identity(topic)
    total, subset = _TOTAL.fullmatch(amount), _SUBSET.fullmatch(cohort)
    bound = _BOUND.fullmatch(contract)
    if not total or not subset or not bound or _CHANGE.search(head + note):
        return _PENDING
    if total["unit"] != subset["unit"] or (
        subset["object"] and subset["object"] != total["object"]
    ):
        return _PENDING
    if (
        oral._NEGATIVE.search(amount)
        or oral._ENTITY.search(amount)
        or goals._BAD_FIELD.search(total["object"])
        or re.search(r"预计|计划|打算|估|约|可能|或|余|多|少|将|拟", amount)
    ):
        return _PENDING
    size, n = _number(total["n"]), _number(subset["n"])
    if not 0 < n < size:
        return _PENDING
    metrics = _metrics(bound["body"])
    unit = total["unit"]
    if any(
        m[2] != unit
        or Decimal(m[1]) > n
        or (total["object"] and not m[0].endswith(total["object"] + "数"))
        for m in metrics
    ):
        return _PENDING
    prefix, body = note.split(",", 1)
    prefix = _context(prefix, subject, version)
    record = rf"同一批{re.escape(subset['method'])}记录"
    verb = r"(?:核对|复核|核验)"
    stamp = re.fullmatch(_TIME + verb + r"(?:了)?" + record, prefix)
    if not stamp:
        stamp = re.fullmatch(record + "于" + _TIME + verb, prefix)
    if not stamp or (total["period"] and bound["period"] and bound["period"] != total["period"]):
        return _PENDING
    limit = _minute(bound, total["period"])
    checked = _minute(stamp, bound["period"] or total["period"])
    if checked > limit or (
        stamp["period"] and stamp["period"] != (bound["period"] or total["period"])
    ):
        return _PENDING
    rows = _rows(note, sources[1].label, body, metrics)
    if any(r.value > n for r in rows):
        return _PENDING
    scope = Scope(
        subject, cohort, version, unit, sources[0].label, size, n, limit, checked, total["object"]
    )
    flags = _hypothesis(metrics, rows)
    # A readout at the cutoff is not evidence that work finished before it.
    # We can ask about conditional magnitude only, never advance to audit.
    if "outside" not in flags:
        return Review(
            "pending", "待核实：哪份记录能证明抽查范围和截止前的实际完成时间？", scope, rows, flags
        )
    i = flags.index("outside")
    return Review(
        "compare",
        f"若能核实是同批抽查且符合截止时间，第{_ORDINAL[i]}项与目标的差异该怎样复核？",
        scope,
        rows,
        flags,
        i,
    )


def _correct(facts: tuple[str, ...], sources: tuple[Source, ...]) -> Review:
    head, original, revision = facts
    topic, contract = head.split(",", 1)
    subject, version = _identity(topic)
    goal = re.fullmatch(rf"(?P<scope>{_ROUND})目标(?:是|为)?(?P<body>.+)", contract)
    if not goal or _CHANGE.search(head + original) or _SAMPLE.search("".join(facts)):
        return _PENDING
    metrics = _metrics(goal["body"])
    cycle = goal["scope"][-1]
    same = rf"(?:本|这|同)一?{cycle}"
    before = re.fullmatch(
        same + r"(?:收工时|结束时|最终|核对后)?(?P<values>.+)", _context(original, subject, version)
    )
    if not before:
        return _PENDING
    rows = list(_rows(original, sources[1].label, before["values"], metrics))
    # Full positive grammar, one replacement, same scope, explicit document.
    # A reference to a record is not itself independent verification.
    record = same + r"(?:签字单|原始记录|台账|签收单)"
    changed = re.fullmatch(
        rf"(?:刚才)?把(?P<field>[\u4e00-\u9fffA-Za-z]{{2,16}})(?:说|报|写|记)错了,"
        rf"(?:复核|核对){record}后,"
        r"更正为(?P<new>[^,]+)(?P<rest>(?:,[^,]+)*)",
        _context(revision, subject, version),
    )
    if not changed:
        # If both values are named, the withdrawn value must match the
        # prior reading for this exact field, including its original unit.
        changed = re.fullmatch(
            rf"据{record},将(?P<field>[\u4e00-\u9fffA-Za-z]{{2,16}})"
            rf"由(?P<old>{_COUNT}\s*{_UNIT})更正为(?P<new>{_COUNT}\s*{_UNIT})"
            r"(?P<rest>(?:,[^,]+)*)",
            _context(revision, subject, version),
        )
    if not changed:
        return _PENDING
    i = [m[0] for m in metrics].index(changed["field"])
    prior = rows[i]
    if "old" in changed.groupdict():
        old, revised = (spans(changed[part], prior.unit) for part in ("old", "new"))
        if (
            len(old) != 1
            or len(revised) != 1
            or old[0].value != prior.value
            or old[0].start != 0
            or old[0].end != len(changed["old"])
            or revised[0].start != 0
            or revised[0].end != len(changed["new"])
        ):
            return _PENDING
        start = len(revision) - len(changed[0]) + changed.start("new")
        new = Reading(
            prior.field,
            revised[0].value,
            prior.unit,
            sources[2].label,
            start,
            start + len(changed["new"]),
        )
    else:
        new = _read(revision, sources[2].label, changed["new"], prior.field, prior.unit)
    retained = changed["rest"].split(",")[1:]
    if retained != ["其余指标不变"] and sorted(retained) != sorted(
        r.field + "没变" for j, r in enumerate(rows) if j != i
    ):
        return _PENDING
    if new.value == prior.value:
        return _PENDING
    rows[i] = new
    scope = Scope(subject, goal["scope"], version, prior.unit, sources[0].label)
    return Review(
        "verify_revision",
        f"更正待核实：哪份同批原始记录能验证第{_ORDINAL[i]}项的新值及其余指标未变？",
        scope,
        tuple(rows),
        _hypothesis(metrics, tuple(rows)),
        i,
        (prior.label, prior.start, prior.end),
    )


def _repeated_measure(facts: tuple[str, ...]) -> bool:
    """A later competing number is not a valid amendment without a revision trail."""
    if len(facts) < 3:
        return False
    _, sep, contract = facts[0].partition(",")
    if not sep:
        return False
    goal = re.fullmatch(_ROUND + r"目标(?:是|为)?(.+)", contract)
    if not goal:
        return False
    try:
        metrics = _metrics(goal[1])
    except ValueError:
        return False
    return any(sum(field in note for note in facts[1:]) > 1 for field, *_ in metrics)


def inspect_snapshot(material: str, *, input_text: str) -> Review | None:
    """Caller owns authentication. Reject non-team, unsupported or ambiguous cases."""
    if input_text != PROJECT_REQUEST:
        return _DENY
    try:
        sources = parse_material(material)
    except ValueError:
        return _DENY
    if not 1 <= len(sources) <= 4 or any(s.ownership != "团队" or source_kind(s) for s in sources):
        return _DENY
    facts = tuple(normalize("NFKC", s.fact).strip().removesuffix("。") for s in sources)
    change = any(_CHANGE.search(f) for f in facts)
    sample = any(_SAMPLE.search(f) for f in facts)
    versions = [tuple(_VERSION.findall(f)) for f in facts]
    if any(versions) and (len(versions[0]) != 1 or any(v != versions[0] for v in versions)):
        return _PENDING
    if not change and not sample:
        if _repeated_measure(facts):
            return _PENDING
        return None
    if any(
        not f
        or len(f) > 420
        or _BLOCK.search(f)
        or any(m[0] not in ("抽检", "抽样") for m in oral._FOREIGN.finditer(f))
        for f in facts
    ):
        return _PENDING
    try:
        return _correct(facts, sources) if change else _sample(facts, sources)
    except ValueError:
        return _PENDING
