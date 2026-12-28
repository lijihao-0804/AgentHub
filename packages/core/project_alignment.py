"""Align explicit measurement names across a goal and its signed observations.

A source's author is not a declaration of individual credit. Role mixing
requires explicit, unique source nouns and a scope review. No order-only match.
"""

from __future__ import annotations

import re
from dataclasses import replace
from unicodedata import normalize

from packages.core import measurement_scope
from packages.core import project_binding as binding
from packages.core import project_followup as follow
from packages.core import project_goals as goals
from packages.core import project_nomination as nom
from packages.core import project_observation_scope as provenance
from packages.core import project_oral_index as index
from packages.core import project_readings as original
from packages.core.project_material import Source
from packages.core.repository_evidence import source_kind

# Only trim syntax at a complete constituent boundary. Do not replace or
# canonicalize field names and do not match a bare dimensional suffix.
_START = re.compile(
    r"[,。;:、!?]|\s+|(?:团队|整组|全队|我们|本次|这轮|同批|此次|本轮|我负责的)?"
    r"(?:验收时|考核时|目标|要求|规定|约定|标准|约好|定下|门槛|验收线|指标|条件)"
    r"(?:是|为|定为|包括|要)?|(?:只|先|还|接着|然后|同时)?(?:看|统计|核对|考核|检查)|"
    r"以及|另外|同时|(?:我的|我方的|本次的|本轮的|我们组的|给自己定的|规定的|约定的|先是|再是|第一是|第二是)"
)
_TRAIL = re.compile(
    r"(?:也|就|还|则|呢|都|应|这项|总计|合计|加起来|控制在|定在|限在|要求|希望|必须|需要|"
    r"必须要|要有|要|得|至少要|上限|下限|这一项|说好|按规定|控制到|限定在|应当)++$"
)
_NOT_A_FIELD = re.compile(
    r"^(?:项目|记录|目标|数据|结果|阶段|说明|最终|合计|我们|要求|本次|次数|数值|累计|"
    r"验收|这一|指标|当前|共计|本周|这次|有个|一个|实际|我们组|需要|任务|这项)$"
)
_BAD_GOAL = re.compile(r"不再|不要求|撤回|放弃|或者|可选|假设|疑似|尝试|应该能|我猜|估计|算错")
_EXCLUDE = re.compile(
    r"不属于|不算在|不代表|口径(?:变了|不同|改了)|(?:另外|其他|另)(?:一|的)?(?:批|组|项目|设备|标段)|"
    r"对照组|参照组|别人的?|仅为|他组|各自|个人成绩|独自|单人|抽样|样本|预演|演练|"
    r"试运行|试算|模拟|尚未|估算|推算|预计|估计|暂定|已废弃|不采用|不要用|外部项目"
)


_STALE = re.compile(
    r"(?:(?:上|前|下)(?:个|一)?(?:自然|工作|会计|财政)?(?:月|年|季度|周期|班次|阶段|批次|周|学期|版本)|"
    r"历史|上年度|往年|旧(?:表|账|记录)|过期|别处|已撤|不采信|仅供参考|未公布|没公布|未披露|尚无)"
)
_NARROW = re.compile(
    r"(?:我|本人|个人)(?:所|已|曾|刚|自己)?(?:经手|负责|接手|承担|参与|完成|办理|处理|提交|承办|接的|分管)(?:过|完|了)?的|"
    r"一部分|其中的|子集|仅(?:含|看|限|统计|包含)|样本内|扣除|剔除|不含|不包括|除去|"
    r"分母(?:变|改|只|仅)|按(?:已|未|待|仅|部分|当中|其中|通过|有效|成功)[^,。!?;]{0,14}(?:计|算|为准)"
)
_DERIVED = re.compile(
    r"(?:的)?(?:增幅|变化量|提升幅度|环比|同比|占比|达成率|目标|差距|增量|差值|变化率|上限|下限|"
    r"参考值|计划值|预估值|预测值|偏差|增长|提升|下降|降幅|提高|降低|相差|高出|超出|低于|少了|多了|减少|增加)"
)
_PREDICATE = re.compile(
    r"(?:(?:实际|实测|最终|正式|验收|测得|测出|复测|复核|统计|读数|结果|合计|总计|累计|共计|"
    r"记录|确认|核实|核对|读到|报表|显示|一共|最后|录得|为|是|有|到|了|后|的|共|达|[, ：:]))*+"
)


def incompatible(texts: tuple[str, ...]) -> bool:
    """Do not let an older fallback turn a derived metric into a raw reading."""
    if not texts:
        return True
    for note in texts[1:]:
        # A new explicit header must itself be bound. A metric or an
        # annotation can be a header without introducing a new subject.
        if match := index._TOPIC.fullmatch(note):
            subject = match[1].strip()
            if subject not in texts[0] and not original._ANNOTATION.fullmatch(subject):
                return True
    if any(_STALE.search(t) or _NARROW.search(t) or index._FOREIGN.search(t) for t in texts[1:]):
        return True
    n = nom._locate(texts)
    if not n:
        return False
    fields = _schema(n) or original._schema(n)
    if not fields:
        return False
    for line in n.notes:
        for field, *_ in fields:
            _, found, tail = line.partition(field)
            if found and _DERIVED.match(tail.strip()):
                return True
    return False


def _observation_owner(text: str) -> bool:
    """A named observer can report a group result, never an individual subtotal."""
    return bool(
        original._COLLECTIVE.search(text)
        or re.search(
            r"(?:这|本|同)(?:一)?(?:次|轮|批|期|班|场|项目|套|台)|全(?:程|部|体|批|量)|"
            r"总表|总账|全场|全部|验收(?:表|单|记录)|原始记录|汇总表|现场(?:的|记录)|最终(?:统计|验收)|"
            r"(?:我|本人)(?:只|当时|负责|是|来)?(?:用|按|查|核对|核实|记录|量了|测量|统计|读表|复测|计时)|"
            r"(?:测量|计时|记录|复核)员|(?:实测|测得|测出|记录显示|清单显示|核对后|读到|量到)",
            text,
        )
    )


_LEADING = re.compile(
    r"^(?:(?:再|先|也|还|同时)?(?:将|把|看|检查|核对|要求|规定|保证)|"
    r"(?:第一|第二|另一个|这两个|前一个|后一个)(?:项|条)?(?:是|看)|"
    r"(?:目标|要求|约定|标准|门槛|指标|定的|说的|条件)(?:是|为)|是|为)++"
)
# Only mask linking words between the complete noun and the comparator.
# Keep offsets, amounts, directions, boundaries and unit checks unchanged.
_LINK = re.compile(
    r"(?:(?:也|就|都|还|才|得|应当|应|须|要|必须|总计|合计|累计|"
    r"加起来|算下来|说好|说定|约好|要求|规定|在|限在|定在|限定在|控制在|希望|为|是|有|需|需要|,|\s))++"
)


def _attachment(n: nom.Nomination, p: nom.Point, start: int, label: str) -> nom.Nomination:
    offset = start + len(label)
    predicate = nom._DIRECTION.search(n.heading, offset, p.start)
    end = predicate.start() if predicate else p.start
    gap = n.heading[offset:end]
    if not gap or len(gap) > 14 or not _LINK.fullmatch(gap):
        return n
    # A proposal may not change the polarity or permit a new target.
    value = n.heading[:offset] + " " * len(gap) + n.heading[end:]
    return (
        replace(n, heading=value) if nom._direction(value, p) == nom._direction(n.heading, p) else n
    )


def _field(prefix: str, notes: tuple[str, ...]) -> str | None:
    marks = list(nom._DIRECTION.finditer(prefix))
    if marks:
        prefix = prefix[: marks[-1].start()]
    text = _TRAIL.sub("", prefix.rstrip().rstrip("，,: "))
    starts = [0] + [m.end() for m in _START.finditer(text)]
    terms = []
    for i in starts:
        part = text[i:].strip()
        # Trim grammatical introductions, never arbitrary prefixes of names.
        if not any(part in line for line in notes):
            part = _LEADING.sub("", part)
        if (
            index._FIELD.fullmatch(part)
            and not index._BAD_FIELD.search(part)
            and not _NOT_A_FIELD.search(part)
            and not nom._DIRECTION.search(part)
        ):
            terms.append(part)
    if not terms:
        return None
    # A repeated full noun can disambiguate a longer heading. Arbitrary
    # substring search would conflate e.g. query time and end-to-end time.
    shared = [k for k in terms if any(k in n for n in notes)]
    return max(shared, key=len) if shared else terms[-1]


def _schema(n: nom.Nomination):
    fields = []
    bound = 0
    for target in n.targets:
        p = n.points[target - 1]
        left = n.heading[bound : p.start]
        bound = p.stop
        direction = nom._direction(n.heading, p)
        label = _field(left, n.notes)
        if direction not in (">=", "<=") or not label or _BAD_GOAL.search(left):
            return None
        if left.count(label) != 1 or _NOT_A_FIELD.fullmatch(label):
            return None
        start = left.rfind(label) + p.start - len(left)
        linked = _attachment(n, p, start, label)
        readings = set()
        for unit in original._units(n, p):
            try:
                _, v, u, d = nom._target(linked, [label, target, unit, 0], target, start)
            except ValueError:
                continue
            readings.add((label, v, u, d))
        if len(readings) != 1:
            return None
        fields.append(next(iter(readings)))
    return tuple(fields)


def _reviewable(sources: tuple[Source, ...], texts: tuple[str, ...]) -> bool:
    owners = {s.ownership for s in sources}
    if not owners or not owners <= {"本人", "团队"} or any(source_kind(s) for s in sources):
        return False
    if nom._screen(sources) or original._title_conflict(texts):
        return False
    if any(original.separate_scopes(x, y) for i, x in enumerate(texts) for y in texts[:i]):
        return False
    if any(_EXCLUDE.search(t) or provenance.withdrawn(t) for t in texts):
        return False
    if len(owners) > 1 and any(original._INDIVIDUAL.search(t) for t in texts):
        return False
    reason = measurement_scope.reason(sources)
    if reason is None:
        return True
    if reason != "ownership":
        return False
    # Different speakers must refer to the same project. A speaker alone
    # cannot establish the scope of an unlabelled private sub-total.
    if not (
        original._COLLECTIVE.search(texts[0])
        or original._one_topic(texts)
        or (sources[0].ownership == "团队" and any(_observation_owner(t) for t in texts[1:]))
        or (
            not re.search(r"给自己|我的(?:目标|要求|指标)|个人|我这边的|单独", texts[0])
            and any(
                s.ownership == "团队" and original._COLLECTIVE.search(t)
                for s, t in zip(sources[1:], texts[1:], strict=True)
            )
        )
    ):
        return False
    if any(
        s.ownership == "本人" and not _observation_owner(t)
        for s, t in zip(sources[1:], texts[1:], strict=True)
    ) and not original._one_topic(texts):
        return False
    compact = [re.sub(r"\s+", "", t) for t in texts]
    return not measurement_scope._content_reason(compact, "团队")


def align(sources: tuple[Source, ...]) -> original.Reading | None:
    texts = tuple(normalize("NFKC", s.fact).strip() for s in sources)
    if not 2 <= len(texts) <= 4 or any(
        not t or len(t) > 420 or nom._TAG.search(t) or goals._CLOCK.search(t) for t in texts
    ):
        return None
    if (
        len({s.label for s in sources}) != len(sources)
        or incompatible(texts)
        or not _reviewable(sources, texts)
    ):
        return None
    n = nom._locate(texts)
    if not n or len(n.targets) != 2:
        return None
    fields = _schema(n) or original._schema(n)
    if not fields or len(fields) != 2 or any(a[0] in b[0] for a, b in (fields, fields[::-1])):
        return None
    metrics = tuple(follow.Metric(*f[:3]) for f in fields)
    plan = goals.GoalList(
        n.heading, tuple(f[:3] for f in fields), "", None, tuple(f[3] for f in fields)
    )
    refs = index._literals(metrics, n.notes)
    if not 1 <= len(refs) <= 24:
        return None
    b = binding.IndexedBrief("本次项目记录", metrics, n.notes, plan, frozenset(), refs, True, True)
    licensed = nom._links(b)
    links = set()
    # Each note needs exactly one named complete metric with a compatible
    # measurement. Keep offsets and all existing disqualifiers intact.
    for k, line in enumerate(n.notes):
        mentions = [j for j, f in enumerate(metrics) if f.field in line]
        if len(mentions) != 1:
            return None
        j = mentions[0]
        field = metrics[j].field
        candidates = [p for p in refs if p.note == k and p.values[j] is not None]
        if len(candidates) != 1 or line.count(field) != 1:
            return None
        ref = candidates[0]
        low = line.index(field) + len(field)
        if (
            ref.start < low
            or ref.start - low > 24
            or re.search(r"[;。!?\n]", line[low : ref.start])
        ):
            return None
        if (
            nom._UNRELIABLE.search(line)
            or nom._invalidated(line, ref.start, ref.end)
            or not nom._whole_quantity(line, ref.start, ref.end)
        ):
            return None
        if any(p.note == k and p.start != ref.start for p in refs):
            return None
        key = (k, ref.start, j)
        if key not in licensed or not _PREDICATE.fullmatch(line[low : ref.start]):
            return None
        links.add(key)
    safe = provenance.screen_anchors(n.heading, n.notes, metrics, refs, frozenset(links))
    b = replace(b, anchors=safe)
    vote = original._unique(b)
    if not vote or sum(x != "0" for x in vote.split(",")) != len(n.notes):
        return None
    return original.Reading(b, vote, "project")
