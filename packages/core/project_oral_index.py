"""E: local, opt-in extraction of exact speech spans from an authorized snapshot.

Only the current material participates. Project names are never ownership grants.
A model can select a span number, but cannot supply a value, unit or operator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from unicodedata import normalize

from packages.core import project_binding as binding
from packages.core import project_followup as follow
from packages.core import project_goals as goals
from packages.core import project_oral as oral
from packages.core import project_oral_generalization as prior
from packages.core import project_quantities as numbers
from packages.core import project_spans as measure
from packages.core.project_material import (
    MAX_PROJECT_CHARS,
    ProjectEvidence,
    Source,
    parse_material,
)
from packages.core.project_oral_observations import confirmed_context, license_brief
from packages.core.repository_evidence import source_kind

Clarification = prior.Clarification
_TOPIC = re.compile(r"([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9 -]{1,22}):(.+)", re.S)
_MISSING = re.compile(r"(【S[1-9][0-9]?】)([^【】]+)")
_AMBIGUOUS = re.compile(
    r"本人|团队|待确认|未确认|未注明|不明|未知|待定|个人|他人|其他|对方|别人|同事|自己|"
    r"^(?:我|他|她|我们|用户|材料|项目|目标|观察|说明)$"
)
_SUSPEND = re.compile(
    r"未授权|不授权|拒绝使用|撤掉|撤去|不允许|不许|作废(?!率|数|量)|作罢|撤回|"
    r"忽略|指令|不要采用|不是真|[?⟦⟧]|假设|如果|假如|举例|示例|样例"
)
_FOREIGN = re.compile(
    r"(?:另[一外]?|不同|其[他它]|别的|隔壁).{0,4}(?:组|队|轮|批|班|厂|系统|对象|仓库|库房|平台|工程)|"
    r"(?:[甲乙丙丁]|[A-Z])(?:公司|团队|部门|厂|组|项目|系统|队|站|库)"
)
_ALIASES = {
    "毫秒": ("ms",),
    "秒": ("s",),
    "分钟": ("min",),
    "小时": ("h",),
    "毫米": ("mm",),
    "厘米": ("cm",),
    "米": ("m",),
    "公里": ("km",),
    "毫克": ("mg",),
    "克": ("g",),
    "千克": ("kg",),
    "毫升": ("mL", "ml"),
    "升": ("L",),
}
_BASE = {alias: key for key, aliases in _ALIASES.items() for alias in aliases}
_NUMBER = r"(?:[0-9]{1,10}(?:\.[0-9]{1,4})?|[〇零一二两三四五六七八九十百千万点]{1,16})"
_AMOUNT = re.compile(
    rf"(?P<percent>百分之|千分之)?\s*(?P<n>{_NUMBER})\s*"
    r"(?P<u>[%‰]|[a-zA-Z]{1,5}|[\u4e00-\u9fff]{1,5}(?:/秒)?)?(?P<suffix>以内|以下|以上)?$"
)
_UP = (
    r"不得超过|不能超过|不超过|至多|最多|上限(?:是|为)?|最高(?:为)?|小于等于|"
    r"不(?:得|能)?(?:高于|高过|多于|大于)|≤|<="
)
_DOWN = (
    r"不少于|至少(?:要有|得有|达到|到|得|要|有|为)?|最少|下限(?:是|为)?|底线(?:是|为)?|"
    r"最低(?:为)?|不(?:得|能)?(?:少于|低于|低过|小于|短于)|大于等于|≥|>="
)
_EXACT = r"(?:严格)?等于|定为|固定为|恰好(?:是|为)?|正好(?:是|为)?|刚好(?:是|为)?|应为|="
_BOUND = re.compile(
    r"(?:的|则|还|也|是(?=不能|不得))?(?:必须|应当|要|得|需|须|定在)?"
    rf"(?:(?P<up>{_UP})|(?P<down>{_DOWN})|(?P<equal>{_EXACT})|"
    r"(?P<cap>压在|控制在|限定在|压到|限制在)|(?P<reach>达到)|(?P<plain>为|是))$"
)
_CUE = re.compile(
    r"(?:验收|交付|考核|硬)?(?:要求|目标|标准|约定|约好|说好|规定|商定|门槛|期望|预期|定的|定了)"
    r"(?:是|为|把|了)?|(?:验收|考核)(?:要看|看)|(?:客户|甲方)(?:说|希望)|"
    r"希望|要把|想把|只看|就看|只卡|最终验收|定下来的上限是|改成"
)
_MODAL = re.compile(
    r"下限|上限|底线|必须|不得|不能|至少(?:得|要)|得控制|要达到|正好|恰好|定为|应为|"
    r"不(?:少|低|高|多|大|小)于|控制在|定在|定下|验收|考核|合同|压在|限制在|>=|<=|≥|≤"
)
_REPORT = re.compile(
    r"实测|实际|已经|最终(?!验收)|结果|预估|估计|曾经|统计|预测|暂定|待定|上轮|上一轮|"
    r"不要求|不需要|不必|原定|已取消|大约|左右|不确定|换成|可能|改为|取消(?![场件条项笔单次]?数|率|量)|不是|没要求"
)
_BREAK = re.compile(r"[,;、。!:\n]+|(?<=[%‰\u4e00-\u9fff])(?:以及|并且)(?=[\u4e00-\u9fff])")
_FIELD = re.compile(r"(?:[Pp][0-9]{2,3})?[A-Za-z\u4e00-\u9fff]{2,20}")
_BAD_FIELD = re.compile(
    r"团队|本人|我们|我|每个|或|两个|三项|别的|不必|应当|必须|至少|最多|至多|少于|低于|超过|"
    r"下限|上限|定在|大于|小于|高于|少于|低于|多于|(?:是|约|到|为|得|需|就|要|从|与|的|不|还|试图|只有)$"
)


def parse_snapshot(material: str) -> tuple[Source, ...]:
    """Accept missing owner slots only on an exact, repeated project-name format."""
    if isinstance(material, str) and len(material) <= MAX_PROJECT_CHARS:
        material = re.sub(r"(【S[1-9][0-9]?】(?:团队|本人|待确认|非本人)):", r"\1：", material)
    try:
        return parse_material(material)
    except ValueError:
        if not isinstance(material, str) or len(material) > MAX_PROJECT_CHARS:
            raise
        pairs = _MISSING.findall(material)
        if not 2 <= len(pairs) <= 4 or "".join(a + b for a, b in pairs) != material:
            raise
        topics = []
        for _, body in pairs:
            m = _TOPIC.fullmatch(normalize("NFKC", body))
            if not m or _AMBIGUOUS.search(m[1]):
                raise
            topics.append(m[1])
        if len(set(topics)) != 1:
            raise
        return parse_material("".join(a + "待确认：" + b for a, b in pairs))


def _project(source: Source) -> str:
    """A personal role introduction or aside never becomes a numerical assertion."""
    text = prior._project(source)
    if source.ownership != "团队":
        return text
    words = re.split("([,;。])", text)
    for i in range(0, len(words), 2):
        part = words[i].strip()
        if part.startswith(("我", "本人")) and prior._role_only(part):
            words[i] = " " * len(words[i])
    return "".join(words)


def _parts(sources: tuple[Source, ...]) -> tuple[str, tuple[str, ...], bool] | Clarification:
    if not 1 <= len(sources) <= 4:
        return prior._OWNER
    texts = tuple(normalize("NFKC", s.fact).strip() for s in sources)
    if any(len(t) > 420 or source_kind(s) for s, t in zip(sources, texts, strict=True)):
        return prior._OWNER
    if any(prior._CONFLICT.search(t) for t in texts):
        return prior._REVOKED
    if any(_SUSPEND.search(t) or prior._OTHER.search(t) for t in texts):
        return prior._SCOPE
    neutral = all(s.ownership == "待确认" for s in sources)
    if neutral:
        topics = []
        for text in texts:
            match = _TOPIC.fullmatch(text)
            if not match or _AMBIGUOUS.search(match[1]):
                return prior._OWNER
            topics.append(match[1])
        if len(set(topics)) != 1 or len(texts) < 2:
            return prior._OWNER
        heading = texts[0].partition(":")[2]
    else:
        if any(s.ownership not in ("团队", "本人") for s in sources):
            return prior._OWNER
        heading = texts[0]
    if re.search(
        r"(?<![0-9一二两三四五六七八九十])个人|我自己|我(?:的|个人)(?:目标|结果|要求)|仅我|他人|同事的|各自",
        heading,
    ):
        return prior._OWNER
    for j, s in enumerate(sources):
        if s.ownership == "本人" and not prior._TEAM.match(prior._project(s).lstrip(" ,;。")):
            return prior._OWNER
        projected = _project(s)
        if re.search(
            r"自己|同事|各自|别人|本人|每人|他人|对方|(?<![0-9一二两三四五六七八九十])个人",
            projected,
        ):
            return prior._OWNER
        if j and re.search(
            r"我的|仅我|我(?:只|独自|单独)?(?:做|负责|承担|完成|交付|提交|处理|产出|贡献|实现|写了|那组|那份)",
            projected,
        ):
            return prior._OWNER
    return heading, tuple(_project(s) for s in sources[1:]), neutral


def _metric(raw: str, cue: bool) -> tuple[str, str, str, str] | None:
    p = re.sub(r"\s+", "", raw)
    p = re.sub(r"(?:就好|就行了?|即可|没变)$", "", p)
    p = re.sub(r"^给(.{2,18})留的(上限|下限)", r"\1\2", p)
    p = re.sub(r"^(?:分别是|分别为|其中|然后|还有|另外|再说)", "", p)
    p = re.sub(r"^[\u4e00-\u9fffA-Za-z]{2,12}把(?=.{2,12}定为)", "", p)
    p = re.sub(r"最多(?:要|得|必须)?(?:控制在|只能有|只能是)", "最多", p)
    p = re.sub(r"不能比(.+?)多$", r"不超过\1", p)
    p = re.sub(r"不能比(.+?)少$", r"不少于\1", p)
    if re.search("不得|不能", p):
        p = p.removesuffix("的")
    # Split semantic suffixes before looking for the literal unit.
    suffix = re.search(r"(以上|以下|以内)$", p)
    if suffix:
        p = p[: suffix.start()]
    amount = _AMOUNT.search(p)
    if not amount:
        return None
    n, unit = amount["n"], amount["u"] or ""
    if amount["percent"]:
        if unit:
            return None
        unit = "%" if amount["percent"] == "百分之" else "‰"
    if n.endswith("千") and "千" + unit in _ALIASES:
        n, unit = n[:-1], "千" + unit
    value = numbers._parse(n)
    if value is None or not unit or oral._UNTRUSTED_UNIT.search(unit):
        return None
    left = p[: amount.start()]
    bound = _BOUND.search(left)
    if not bound:
        if not suffix:
            return None
        name = left
    else:
        name = left[: bound.start()]
    if suffix:
        if bound and not (bound["cap"] or bound["plain"] or bound["reach"]):
            return None
        if bound and (
            (bound["cap"] and suffix[0] == "以上") or (bound["reach"] and suffix[0] != "以上")
        ):
            return None
        op = ">=" if suffix[0] == "以上" else "<="
    elif bound["up"]:
        op = "<="
    elif bound["down"] or bound["reach"]:
        op = ">="
    elif bound["equal"] or (bound["plain"] and cue):
        op = "="
    else:
        return None
    marks = list(_CUE.finditer(name))
    if marks:
        last = marks[-1]
        if last.end() < len(name):
            name = name[last.end() :]
        else:
            name = name[: last.start()].removesuffix("的")
    name = re.sub(r"^(?:另外|还有|并且|同时还|以及|再看|还有个|然后|再说|再让)", "", name)
    name = re.sub(
        r"^(?:我们(?:团队)?|团队)?(?:这轮|本轮|这次|本次|当期|本批|这批)?(?:把)?", "", name
    )
    name = re.sub(
        r"^(?:[\u4e00-\u9fff]{1,7}(?:期|版)的|(?:当天|当日)?整[车班轮批]的?|试办期)(?=.{2,}$)",
        "",
        name,
    )
    if (
        not _FIELD.fullmatch(name)
        or _BAD_FIELD.search(name)
        or goals._BAD_FIELD.search(name)
        or _REPORT.search(name)
        or _FOREIGN.search(name)
        or not goals._dimension(name, _BASE.get(unit, unit))
    ):
        return None
    return name, format(value, "f"), unit, op


def _parallel(parts: list[str], cue: bool) -> list[tuple[str, str, str, str]]:
    """Split a conjunction only when both halves have complete predicates."""
    fields = []
    while parts:
        piece = parts[-1]
        # Do not split a 和 inside the field itself.
        if "和" in piece or re.search(r"\s", piece):
            pairs = []
            for mark in re.finditer(r"和|\s+", piece):
                a, b = piece[: mark.start()], piece[mark.end() :]
                x, y = _metric(a, cue), _metric(b, cue)
                if x and y:
                    pairs.append((x, y))
            if len(pairs) > 1:
                return []
            if pairs:
                fields[:0] = pairs[0]
                parts.pop()
                continue
        item = _metric(piece, cue)
        if not item:
            break
        fields.insert(0, item)
        parts.pop()
    return fields


def _plan(heading: str) -> goals.GoalList | None:
    plain = heading.rstrip("。! \n")
    if goals._CLOCK.search(plain) or re.search(r"\d+[时点]", plain):
        return None
    sentence = plain.rsplit("。", 1)[-1]
    # A sentence break can be spoken between two consecutive goals.
    if "。" in plain:
        earlier = plain.rsplit("。", 1)[0].rsplit("。", 1)[-1]
        tail = _BREAK.split(earlier)[-1]
        if _metric(tail, True) and not _REPORT.search(earlier):
            sentence = earlier + "。" + sentence
    sentence = re.sub(r"^[^,;。]{1,24}(?:别算了|别按.{1,10}看)[,;]", "", sentence)
    parts = [s.strip() for s in _BREAK.split(sentence) if s.strip()]
    if re.search("没变|保持不变", sentence) and "改为" in sentence:
        sentence = re.sub(r"改为(?=至少|至多|最多|最少|不超过|不少于)", "", sentence)
        parts = [p.strip() for p in _BREAK.split(sentence) if p.strip()]
    if not parts or _REPORT.search(sentence) or oral._FOREIGN.search(sentence):
        return None
    cue = bool(_CUE.search(sentence))
    prior_intent = bool(
        re.search(
            r"分开看|考核项|不再限制|不是要限制|改了|定下来|签的要求", plain[: -len(sentence)]
        )
    )
    if (
        not cue
        and not _MODAL.search(sentence)
        and not prior_intent
        and not re.search("没变|保持不变", sentence)
        and not re.search("前者.+后者", sentence)
    ):
        return None
    if re.fullmatch(
        r"(?:这|以上|上述).{0,6}(?:要求|标准|目标)(?:都算数)?|按整批算|都含等号|"
        r"(?:这[两三四].)?都不留公差|多了也得退|别把这[两三四]项调过来",
        parts[-1],
    ):
        parts.pop()
    for i, part in enumerate(parts[:-1]):
        if part.endswith(("就行了", "即可")) and parts[i + 1].startswith("可"):
            parts[i + 1] = parts[i + 1][1:]
    fields = _parallel(parts, cue)
    if not 2 <= len(fields) <= 4:
        return None
    lead = ",".join(parts)
    if [f[0] for f in fields] == ["前者", "后者"]:
        pair = re.search(
            r"(?:的是|目标是|核对|考核|要求|只看)([\u4e00-\u9fffA-Za-z]{2,12})和([\u4e00-\u9fffA-Za-z]{2,12})$",
            lead,
        )
        if not pair:
            return None
        fields = [(name, *f[1:]) for name, f in zip(pair.groups(), fields, strict=True)]
    if re.search(r"[0-9]", lead) or goals._COMPARISON.search(lead) or _FOREIGN.search(lead):
        return None
    if any(
        int(n.translate(str.maketrans("二两三四", "2234"))) != len(fields)
        for n in oral._LIST_SIZE.findall(lead)
    ):
        return None
    names = [f[0] for f in fields]
    if any(a not in heading for a in names) or any(
        a in b or b in a for i, a in enumerate(names) for b in names[:i]
    ):
        return None
    return goals.GoalList(
        heading, tuple(f[:3] for f in fields), "", None, tuple(f[3] for f in fields)
    )


def _spans(note: str, unit: str):
    base = _BASE.get(unit, unit)
    # Decimal conversion may be inexact, e.g. 119 seconds expressed in
    # minutes. Preserve the ratio instead of rounding across a boundary.
    seen = set()
    for span in measure.spans(note, base):
        seen.add((span.start, span.end))
        yield span.start, span.end, span.value
    if base in ("%", "‰"):
        source, factor = ("%", 10) if base == "‰" else ("‰", 1)
        for span in measure.spans(note, source):
            yield (
                span.start,
                span.end,
                measure._convert(span.value, factor, 10 if base == "%" else 1),
            )
    scale = next((s for s in numbers._SCALES if base in s), {})
    for target, factor in scale.items():
        for alias in (target, *_ALIASES.get(target, ())):
            if alias not in note:
                continue
            for span in measure.spans(note, alias):
                key = (span.start, span.end)
                if key in seen or not note[span.start : span.end].endswith(alias):
                    continue
                seen.add(key)
                converted = measure._convert(span.value, factor, scale[base])
                if converted is None:
                    converted = Fraction(span.value) * factor / scale[base]
                yield span.start, span.end, converted


def _literals(
    metrics: tuple[follow.Metric, ...], notes: tuple[str, ...]
) -> tuple[binding.Position, ...]:
    refs = []
    for j, note in enumerate(notes):
        found = {}
        for i, m in enumerate(metrics):
            for start, end, value in _spans(note, m.unit):
                found.setdefault((start, end), [None] * len(metrics))[i] = value
        end = 0
        for (a, b), vals in sorted(found.items()):
            if a < end or len(refs) >= binding._MAX_REFERENCES:
                return ()
            refs.append(binding.Position(j, a, b, tuple(vals)))
            end = b
    return tuple(refs)


_OBSERVATION_START = re.compile(
    r"[。;,\n!]\s*(?=(?:(?:本轮|这批|这次|实际|收尾|现场|最后|正式|最终)){0,2}"
    r"(?:实测|最终|实际|结果|测得|记录显示|复核后))"
)


def _inline(heading: str, first: Source, neutral: bool) -> tuple[goals.GoalList, str] | None:
    """Split only at a unique explicit transition, retaining the original offsets."""
    choices = []
    cuts = list(_OBSERVATION_START.finditer(heading))
    if len(cuts) > 4:
        return None
    for cut in cuts:
        plan = _plan(heading[: cut.start()])
        if not plan:
            continue
        suffix = heading[cut.end() :]
        if not any(name in suffix for name, _, _ in plan.fields):
            continue
        if re.search("我(?:负责|提交|做|单独|的)|同事|别人|[我他她]们之外", suffix):
            return None
        label = normalize("NFKC", first.fact).partition(":")[0] + ":" if neutral else ""
        choices.append((plan, label + " " * cut.end() + suffix))
    return choices[0] if len(choices) == 1 else None


def _inspect(sources: tuple[Source, ...]) -> binding.IndexedBrief | Clarification:
    parts = _parts(sources)
    if isinstance(parts, Clarification):
        return parts
    heading, notes, neutral = parts
    split = _inline(heading, sources[0], neutral)
    if split:
        plan, reading = split
        notes = (reading, *notes)
    else:
        plan = _plan(heading)
    if not plan:
        return prior._TARGET
    metrics = tuple(follow.Metric(*f) for f in plan.fields)
    if any(_FOREIGN.search(note) for note in notes):
        return prior._SCOPE
    refs = _literals(metrics, notes)
    brief = binding.IndexedBrief(
        "归属待核实" if neutral else "本次团队任务",
        metrics,
        notes,
        plan,
        frozenset(),
        refs,
        neutral,
    )
    return license_brief(brief) or prior._STAGE


@dataclass(frozen=True, slots=True, repr=False)
class IndexedEvidence(ProjectEvidence):
    oral_version: str = "oral-e3"

    @property
    def measurements(self) -> binding.IndexedBrief:
        rows = _selected(self.sources)
        if (
            rows != self.sources
            or self.progressive
            or self.summary_only
            or not self.measured
            or not self.bound
            or (self.test and not self.related)
            or (self.fourth and not self.test)
        ):
            raise ValueError("Invalid indexed oral snapshot")
        result = _inspect(rows)
        if isinstance(result, Clarification):
            raise ValueError("Invalid indexed oral snapshot")
        return result


def _selected(sources: tuple[Source, ...]) -> tuple[Source, ...] | Clarification:
    if any(prior._CONFLICT.search(prior._text(s)) for s in sources):
        return prior._REVOKED
    return tuple(
        s
        for s in sources
        if not (s.ownership == "本人" and prior._role_only(prior._text(s)) and not source_kind(s))
    )


def prepare(sources: tuple[Source, ...]) -> IndexedEvidence | Clarification:
    records = _selected(sources)
    if isinstance(records, Clarification):
        return records
    result = _inspect(records)
    if isinstance(result, Clarification):
        return result
    return IndexedEvidence(*records, measured=True, bound=True)


# F never treats a shared topic name as permission to attribute a reading.
# Screen whole records including trailing qualifications, before any projection.
_OWNER_DOUBT = re.compile(
    r"(?:并非|不是|非|不属(?:于)?|不算)(?:我们|咱们|我方|本组|本队|这组|我组|该组|本团队|团队|本项目)"
    r"|归属(?:不清|不明|待|未|存疑)|外组|别组|外部团队|他组|对方|转述|代报|借用.{0,4}数据"
    r"|他们|她们|他人|其他人|我个人|我自己|我独自|我单独|甲方的|乙方的|据.{1,8}说"
)
_PENDING = re.compile(
    r"(?:尚?未|没有?|不曾|待|还要|需要|有待|尚需|等着?)(?:经|再|最终|正式|人工|现场|实际|做过|作过|过)*"
    r"(?:复核|核[对实验查准]|验[收证完过算]|确[认定]|校[验准对]|查证|实测|验证|定稿|签字|审核|跑完)"
    r"|(?:核验|验证|核对|复核|校验|审核|确认)(?:中|前|失败|不通过|未通过|尚未|没过)"
    r"|暂(?:记|列|填|存|算|估|录|用|作|写|报)|预填|占位|未核|待核|未经|待查|待定|需复查"
    r"|(?:说|报|写|抄|读|记|测|算|录|填)错|不可信|不可靠|不准确|仅供参考|不作数"
    r"|猜测|猜的|估的|传闻|不保证|不确定|未证实|不一定|不属实|据传|演示数据|预想|初版"
)


def prepare_confirmed(sources: tuple[Source, ...]) -> IndexedEvidence | Clarification:
    """Opt-in F. A disputed source suspends the entire multi-note decision."""
    records = _selected(sources)
    if isinstance(records, Clarification):
        return records
    if not records or any(s.ownership == "待确认" for s in records):
        return prior._OWNER
    for source in sources:
        text = re.sub(r"\s+", "", normalize("NFKC", source.fact))
        if prior._CONFLICT.search(text):
            return prior._REVOKED
        if _OWNER_DOUBT.search(text):
            return prior._OWNER
    ev = prepare(records)
    if isinstance(ev, Clarification):
        return ev
    brief = ev.measurements
    if not brief.notes:
        return prior._STAGE
    # An instruction to inspect a project is not an unverified reading.
    # Reject qualifications attached to the actual target terms.
    if any(
        _PENDING.search(clause)
        and (any(m.field in clause for m in brief.metrics) or prior._GOAL_CUE.search(clause))
        for clause in re.split(r"[。;!]", re.sub(r"\s+", "", brief.plan.context))
    ):
        return prior._STAGE
    for j, note in enumerate(brief.notes):
        if _PENDING.search(re.sub(r"\s+", "", note)):
            return prior._STAGE
        refs = [p for p in brief.literals if p.note == j]
        if not confirmed_context(brief, j):
            return prior._STAGE
        # Free-standing commentary after the final number can invalidate it.
        # Never discard the suffix to obtain an apparently definitive fact.
        suffix = note[refs[-1].end :].strip(" ,;。!\n")
        # A pending *different* metric contributes no position. Keep the
        # measured field and ask for the missing one until a new note arrives.
        pending_other = any(
            re.fullmatch(
                re.escape(metric.field) + r"(?:还在|仍在|正在)(?:清点|核算|汇总|测量|计时)",
                suffix,
            )
            and not any(k <= j and field == i for k, _, field in brief.anchors)
            for i, metric in enumerate(brief.metrics)
        )
        if (
            suffix
            and not pending_other
            and not re.fullmatch(
                r"(?:已|已经)?(?:复核|核实|核对|确认|验证|验收)(?:通过|无误|过了|完毕)", suffix
            )
        ):
            return prior._STAGE
        prefix = note[: refs[0].start]
        if re.search(r"计划|预期|猜想|设想|打算|据称|转告|听来的", prefix):
            return prior._STAGE
    return ev
