"""Local observation licensing for E. No values are filled from context or predictions."""

from __future__ import annotations

import re
from dataclasses import replace
from decimal import Decimal

from packages.core import project_binding as binding
from packages.core import project_oral as oral
from packages.core import project_oral_generalization as prior
from packages.core.project_evidence import separate_scopes

_DELIM = re.compile(r"[,;。!、\n]+")
_SLOT = re.compile(
    r"(?:再说|先报|先说|再报|先看|至于|补充|本轮|这轮|这次|本次)?"
    r"(?:(?:第([一二三四1234])|首|最后一)(?:个|项)(?:指标)?|前者|后者|"
    r"另(?:外)?一(?:项|个)|(?:余下|剩下|还差)的?那?一?(?:项|个))"
    r"(?:呢|啊)?[, ]?(?:最后|最终|本轮|这轮|实际|测得|实测|复核|核实|复测|读数|结果){1,3}"
    r"(?:是|为|:|=|有)?"
)
_OTHER_STAGE = re.compile(
    r"目标|要求|原定|计划|至少|最多|至多|上限|下限|初[次测步始稿]|起初|最初|之前|此前|先前|"
    r"快报|预演|上轮|上次|上一[轮次]|前一次|前一轮|旧版|草稿|输入|送审|送检|初报|原来"
)
_BAD_VALUE = re.compile(
    r"样例|举例|仅供|大致|前一[次批轮]|上一?[批次轮]|明天|预计|估[计算]|预估|估测|"
    r"还差|至少|至多|最多|不少于|超过|大于|小于|下限|上限|要求|目标|待复核|"
    r"左右|接近|近似|差不多|预案|草稿|预算|约为|可能|推测|我自己|送审量|送检量|"
    r"投料|原料|进料|输入|中间值|最初|打算|自评|理论|拟定|暂定|初步|初测|预测|抽检|抽样|局部"
)
_FINAL = re.compile(r"最终|最后|正式|实测|测得|复测|终审|复验|收尾|实际|本轮|这轮|确认|复核|终测")
_UNCERTAIN = re.compile(
    r"(?:前|上|下)(?:一)?个?(?:版本|项目|批次|班次)|旧(?:版|批|轮|值|数据|记录)|第[一二三四五六七八九0-9]阶段|中间阶段|半程|"
    r"只.{0,6}一半|一部分|进行中|仍在|还在(?:测|跑|验|算|统计|整理)|"
    r"仅供参考|来源不明|口径不同|待验|待复核|待审|尚未结束|不详|存疑|未经|"
    r"初稿|未完成|尚未|未必|刚开始|对照批|其中一组|仅限|试验组|只算了|预演|预发布|"
    r"临时数据|来自客户|测试环境"
)
_DIRECT = re.compile(
    r"(?:则|也|才|就|只有|只|刚好|恰好|一共|总共|合计|仍|还|为|是|:|=|有|了|的|"
    r"实际|实测|最终|最后|数据|结果|读数|终审|终测|终验|测得|量得|本次|本轮|这轮|这次|"
    r"确认|核对|复核|复测|核实|复验|称重|得到|算出|统计|得出|出来|下来|收尾|回放|计时|"
    r"测量|正式环境|正式|本批|整批|这批|核算|计算|现场|记录|累计|用了|写的|查完|"
    r"复查|验收后|验收时|压测|汇总|时|用时|计|值|打|算|量|挂|称|读)++"
)
_WITNESS = re.compile(
    r"(?:我|我们)?(?:刚才|刚|又|再|也|已)?(?:核对|测量|复核|核实|确认|核|测|统计|量|查|记录|"
    r"复测|计时|量过|统计过|核过|过磅|复查|清点|对过|回看)(?:过|了|完|过了|了一遍)?"
    r"(?:一下|一遍|表|原始记录|记录|日志|单据)?"
)
_FRAME = re.compile(
    r"(?:说的|我说的|指的|看的)?是?(?:整场|整首|整批|整柜|整车|整轮|本批|这批|当期|本期|本轮|这轮)"
)
_NEGATIVE_CONTEXT = re.compile(
    r"没把[^,。;0-9]{1,10}(?:算进去|计入|算入)|[^,。;0-9]{1,10}没算作[^,。;0-9]{1,8}|"
    r"(?:看的|读的|用的|查的)不是[^,。;0-9]{1,10}(?:表|单|记录|日志)|"
    r"不是(?:最上面|上面|下面|最下面|中间|单独)那[层批件个台]|不是说.{1,8}为零"
)

# A reported rehearsal never supplies a reading. Supersession requires a
# single named field, one explicit contrast and a terminal formal record.
_PHASE_CHANGE = re.compile(
    r",?(?:我)?(?:刚才|刚开始|最初|之前|起初|原来)?"
    r"(?:把(?:预演|彩排|测试)(?:当|当成)正式(?:跑|算|报)?了|"
    r"(?:报|说|读)的(?:是)?(?:测试环境|预演|彩排|演练)(?:的)?)"
    r",正式(?:环境|这轮|场次|运行|验收)(?:实测|测得|记录|结果|最终|实际)?(?:是|为|:|=)?"
)
_PROVISIONAL = re.compile(r"的?(?:初报|快报|初稿|临时报表)(?:记|报|写)(?:为|作|成|的是)")
_FINAL_RECORD = re.compile(
    r"了?,(?:现|现在)?(?:更正|纠正|修正)(?:一下)?,"
    r"(?:终审|终验|最终复核|正式核定|最终签字单)(?:值|结果)?(?:是|为|:|=)"
)


def _transition(b: binding.IndexedBrief, j: int) -> tuple[binding.Position, int] | None:
    """No cross-note corrections. A competing record remains a conflict."""
    note = b.notes[j]
    refs = [ref for ref in b.literals if ref.note == j]
    if not 1 <= len(refs) <= 2 or note[refs[-1].end :].strip(" 。!"):
        return None
    head = note[: refs[0].start]
    if b.unconfirmed_owner:
        head = head.partition(":")[2]
    matches = [i for i, m in enumerate(b.metrics) if head.strip().startswith(m.field)]
    if len(matches) != 1:
        return None
    i = matches[0]
    if any(r.values[i] is None for r in refs):
        return None
    lead = head.strip().removeprefix(b.metrics[i].field)
    if len(refs) == 1:
        if not _PHASE_CHANGE.fullmatch(lead) or re.search("测试环境|彩排|预演", b.plan.context):
            return None
    else:
        gap = note[refs[0].end : refs[1].start]
        if not _PROVISIONAL.fullmatch(lead) or not _FINAL_RECORD.fullmatch(gap):
            return None
        if refs[0].values[i] == refs[1].values[i]:
            return None
    return refs[-1], i


def _context_ok(heading: str, note: str, fields: tuple[str, ...]) -> bool:
    # An unrelated cohort/version cannot be joined by a single matching noun.
    if separate_scopes(heading, note) or oral._new_subject(note, heading):
        return False
    versions = set(re.findall(r"(?i)v[0-9]+(?:\.[0-9]+)*", heading + " " + note))
    if len({v.lower() for v in versions}) > 1:
        return False
    for part in _DELIM.split(note):
        text = part
        for field in fields:
            text = text.replace(field, "")
        if not text or _NEGATIVE_CONTEXT.fullmatch(text):
            continue
        if _UNCERTAIN.search(text):
            return False
        if _OTHER_STAGE.search(text) and re.search("[0-9]", text):
            # The old reading is kept as a distractor. It cannot establish a link.
            if re.search(r"初报|最初|初测|之前|上轮|前一次|前一轮|上次|上一[次轮]|快报|原定", text):
                if _FINAL.search(note[note.find(part) + len(part) :]):
                    continue
        if (
            oral._FOREIGN.search(text)
            or prior._DUBIOUS.search(text)
            or oral._UNCERTAIN.search(text)
        ):
            return False
        if oral._RETRACT.search(text):
            return False
    return True


def _reference(
    b: binding.IndexedBrief, ref: binding.Position, links: set[tuple[int, int, int]], prefix: str
) -> int | None:
    match = _SLOT.fullmatch(prefix)
    if not match:
        return None
    if match[1]:
        i = int(match[1].translate(str.maketrans("一二三四", "1234"))) - 1
        return i if i < len(b.metrics) else None
    if "前者" in prefix or "后者" in prefix:
        return int("后者" in prefix) if len(b.metrics) == 2 else None
    if "首" in prefix:
        return 0
    if "最后一项" in prefix or prefix.startswith("最后"):
        return len(b.metrics) - 1
    # Every previous literal must be licensed and unambiguous. A distractor,
    # competing value, repeated reading, or unit mismatch defeats this shortcut.
    prior_brief = replace(b, anchors=frozenset(links))
    missing = set(range(len(b.metrics)))
    for p in b.literals:
        if p.note >= ref.note:
            break
        ids = [i for i in missing if binding._in_scope(prior_brief, p, i)]
        if len(ids) != 1:
            return None
        missing.remove(ids[0])
    return missing.pop() if len(missing) == 1 else None


_ORDERED = re.compile(
    r"(?:(?:按|按照)(?:上述|上面|指标|原来|原有|原定|原|前面)?(?:的)?顺序[,;]?)?"
    r"(?:本批|这轮|本轮)?(?:最终|实测|实际|复测|核实|现场测得)"
    r"(?:值|结果)?(?:依次|分别)(?:是|为|:)"
)


def _within_note(b: binding.IndexedBrief, j: int) -> dict[tuple[int, int], int]:
    """Require a complete enumeration or isolated, nonrepeated ordinals."""
    refs = [p for p in b.literals if p.note == j]
    if not 2 <= len(refs) <= len(b.metrics):
        return {}
    note = b.notes[j]
    if note[refs[-1].end :].strip(" 。!\n"):
        return {}
    lead = note[: refs[0].start]
    if b.unconfirmed_owner:
        lead = lead.partition(":")[2]
    pieces = [lead]
    for first, second in zip(refs, refs[1:], strict=False):
        gap = note[first.end : second.start].strip()
        if not gap or gap[0] not in ",;、。\n":
            return {}
        pieces.append(gap[1:])
    pieces = [re.sub(r"\s+", "", text) for text in pieces]
    if len(refs) == len(b.metrics) and _ORDERED.fullmatch(pieces[0]) and not any(pieces[1:]):
        return {(j, p.start): i for i, p in enumerate(refs)}
    slots = {}
    for p, clause in zip(refs, pieces, strict=True):
        if not re.search("第[一二三四1234]|首项|最后一项|前者|后者", clause):
            return {}
        i = _reference(b, p, set(), clause)
        if i is None or i in slots.values():
            return {}
        slots[j, p.start] = i
    return slots


def _tail(text: str, heading: str) -> bool:
    if not text or _DIRECT.fullmatch(text) or _WITNESS.fullmatch(text):
        return True
    if _BAD_VALUE.search(text):
        return False
    if re.fullmatch(r"(?:实测|测得|复测|复核后|记录显示)(?:值)?达到", text):
        return True
    readout = re.fullmatch(r"(.{2,12})(?:上|里)的?(?:实测|复核|测量)(?:值|结果)?(?:为|是)?", text)
    if readout and readout[1] in heading:
        return True
    if re.fullmatch(
        r"(?:按|据|从|根据|照)?[^0-9,;。]{0,9}(?:单|表|日志|记录|台账|仪器|仪|秤|表格)"
        r"(?:上|里|中|内)?(?:记的|写的|写着|记录的|统计的|查到的|得出的|读的|读出来|量出来|算出来|核对后)?"
        r"(?:是|为|:|=|有)?",
        text,
    ):
        return True
    return prior._readout(text, heading)


# Positive vocabulary only. Relative periods, unknown names, stages, environments,
# comparisons and free text are deliberately not accepted by this extension.
_REPORT_FRAME = re.compile(
    r"(?P<scope>[东西南北][区场站仓馆厂院侧厅店]|[早中晚夜白]班|"
    r"(?:周|星期)[一二三四五六日天]|线[上下]|(?:首|次|第[一二三四五六七八九十])场)"
    r"(?:最终|正式)(?:实测|测得)"
)


def _same_frame(b: binding.IndexedBrief, before: str) -> bool:
    """Permit a repeated initial frame only for a complete direct report."""
    match = _REPORT_FRAME.fullmatch(before)
    if not match or b.unconfirmed_owner or len(b.notes) != 1 or not b.plan:
        return False
    marker = match["scope"] + "目标:"
    if not b.metrics or not b.plan.context.startswith(marker + b.metrics[0].field):
        return False
    goals = b.plan.context[len(marker) :].split(",")
    if len(goals) != len(b.metrics):
        return False
    # A subsequent scope change, amendment or disclaimer must never be
    # promoted by this exception. Do not normalize or renumber any positions.
    if len(b.literals) != len(b.metrics):
        return False
    note = b.notes[0]
    end = 0
    for j, (ref, metric) in enumerate(zip(b.literals, b.metrics, strict=True)):
        if not re.fullmatch(
            re.escape(metric.field)
            + r"(?:至少|至多|不超过|不少于|最多|最少)"
            + r"[0-9]+(?:\.[0-9]+)?"
            + re.escape(metric.unit),
            goals[j],
        ):
            return False
        if ref.note or ref.values[j] is None:
            return False
        if note[end : ref.start] != (before if j == 0 else ",") + metric.field:
            return False
        if not re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)?" + re.escape(metric.unit), note[ref.start : ref.end]
        ):
            return False
        end = ref.end
    return note[end:] in ("", "。")


def _linked(
    b: binding.IndexedBrief,
    ref: binding.Position,
    links: set[tuple[int, int, int]],
    old_links: frozenset,
) -> int | None:
    heading = b.plan.context
    note = b.notes[ref.note]
    left = note[: ref.start]
    if b.unconfirmed_owner:
        left = left.partition(":")[2]
    prefix = re.sub(r"\s+", "", left)
    suffix = note[ref.end :].strip()
    if re.match(
        r"到|至|或|多|余|上下|左右|上下浮动|以上|以下|以内|未|不|仅|只是|附近|[~±+/-]", suffix
    ):
        return None
    if not suffix.strip("。!"):
        slot = _reference(b, ref, links, prefix)
        if slot is not None:
            return slot
    clauses = _DELIM.split(prefix)
    current = clauses[-1]
    names = [m.field for m in b.metrics]
    for offset in range(1, min(len(clauses), 3) + 1):
        topic = clauses[-offset]
        named = [i for i, name in enumerate(names) if name in topic]
        if named:
            break
    if len(named) != 1:
        return None
    i = named[0]
    before, _, after = topic.rpartition(names[i])
    before = re.sub(r"^(?:实测|实际|结果|复核后|最终|测得|正式|记录显示){1,3}:", "", before)
    if before and not (
        prior._PREFIX.fullmatch(before)
        or _same_frame(b, before)
        or before.removesuffix("的") in heading
        or (
            before.startswith("同一")
            and len(before.removesuffix("的")) >= 4
            and before[2:].removesuffix("的") in heading
        )
        or re.fullmatch(
            r"(?:这里|至于|本次|最终|最后|实际上|当前|实际|正式环境|正式|本轮|这轮|"
            r"复测后|再测|复查后|复核后|校正后|重新校正后|验收区的|这[辆台个架艘条次批份车].{0,5}的?)++",
            before,
        )
        or (ref.note, ref.start, i) in old_links
    ):
        return None
    if offset == 1:
        if _BAD_VALUE.search(after) or _BAD_VALUE.search(before):
            return None
        if not (_tail(after, heading) or (ref.note, ref.start, i) in old_links):
            return None
    else:
        if not current or not _tail(current, heading) or _BAD_VALUE.search(current):
            return None
        if offset == 3 and not _NEGATIVE_CONTEXT.fullmatch(clauses[-2]):
            return None
        if _OTHER_STAGE.search(after):
            if not _FINAL.search(current) or not re.fullmatch(
                r"(?:的)?(?:目标|要求|原定|预计|计划)(?:是|为|:|=)?.+", after
            ):
                return None
        elif after and not (
            after in ("呢", "啊", "呀", "够了")
            or _WITNESS.fullmatch(after)
            or _FRAME.fullmatch(after)
            or re.fullmatch(r"从.{1,12}(?:开始计|开始算|起算)", after)
            or (ref.note, ref.start, i) in old_links
        ):
            return None
    return i


def license_brief(b: binding.IndexedBrief) -> binding.IndexedBrief | None:
    fields = tuple(m.field for m in b.metrics)
    notes = b.notes
    # The heading may omit a version, batch or team that changes between
    # readings. Compare observations to one another as well as to the heading.
    scopes = []
    for raw in notes:
        context = raw.partition(":")[2] if b.unconfirmed_owner else raw
        for name in fields:
            context = context.replace(name, "")
        if any(separate_scopes(previous, context) for previous in scopes):
            return None
        scopes.append(context)
    batches = set(binding._BATCH.findall(" ".join([b.plan.context, *scopes])))
    if any(m.unit == "批" for m in b.metrics):
        # 14批 is a quantity here. 第14批 and 批次14 are identities.
        batches = {marker for marker in batches if not re.fullmatch(r"[0-9]+批", marker)}
    if len(batches) > 1:
        return None
    for axis in (
        r"早班|中班|晚班|夜班|白班",
        r"上午|下午|晚上|中午",
        r"(?:周|星期)([一二三四五六日天])",
    ):
        if len({x.replace("天", "日") for t in scopes for x in re.findall(axis, t)}) > 1:
            return None
    revised = {}
    for j, raw in enumerate(notes):
        if change := _transition(b, j):
            revised[j] = change
            continue
        note = raw.partition(":")[2] if b.unconfirmed_owner else raw
        if not _context_ok(b.plan.context, note, fields):
            return None
        remaining = ",".join(c for c in _DELIM.split(note) if not _NEGATIVE_CONTEXT.fullmatch(c))
        if prior._negative(remaining, b.metrics):
            return None
    previous = prior._anchors(b, b.plan.context)
    links = set()
    local = {}
    for j in range(len(notes)):
        local.update(_within_note(b, j))
    for r in b.literals:
        if r.note in revised:
            latest, idx = revised[r.note]
            if latest == r:
                links.add((r.note, r.start, idx))
            continue
        i = local.get((r.note, r.start))
        if i is None:
            i = _linked(b, r, links, previous)
        elif r.values[i] is None:
            return None
        if i is not None and r.values[i] is not None:
            links.add((r.note, r.start, i))
        elif any(j == r.note for j, _, _ in links):
            tail = _DELIM.split(notes[r.note][: r.start])[-1]
            if _FINAL.search(tail) or not tail.strip():
                return None
    result = replace(b, anchors=frozenset(links))
    for j, note in enumerate(notes):
        linked = [
            (i, r.values[i])
            for r in b.literals
            if r.note == j
            for i in range(len(fields))
            if binding._in_scope(result, r, i)
        ]
        if not linked:
            return None
        if prior._BELOW_LIMIT.search(note):
            if len(linked) != 1:
                return None
            i, value = linked[0]
            if b.plan.operators[i] != "<=" or value > Decimal(b.metrics[i].number):
                return None
    return result


# F only. A field link is necessary but not sufficient for a server choice.
# Recheck it without D's permissive legacy anchors. Account for every other
# numerical mention, including those excluded from the final reading.
_SUPERSEDED = re.compile(
    r"目标|要求|原定|之前|此前|上一?轮|前一轮|初报|初测|快报|"
    r"(?:送审|送检|输入|投料|进料)(?:总量|数量|总数|量|数)?"
)

_REPORT_CONTEXT = re.compile(
    r"(?:我|我们)?(?:刚|刚才|又|重新)?(?:对|核对|复核|核实|查阅|核查|查|查看|回看|检查)"
    r"(?:了|过|过了)?(?:原|原始|汇总|交接|签收|验收|计时|测量|现场|出厂|出库|入库)?"
    r"(?:计时器|仪器|秤|表|单|日志|记录|单据|台账)|"
    r"(?:我)?(?:再|先)?(?:说|补充|说明)(?:一下|下)|"
    r"(?:最终|最后|实测|实际|目前|本批|本轮|这轮|这批|正式|现场|复核|复查|测量|核对|结果|记录显示)"
    r"(?:过|完了|后|无误|通过|完毕|了)?|"
    r"(?:早班|晚班|中班|白班|夜班|上午|下午|晚上|中午|(?:周|星期)[一二三四五六日天])"
)


def confirmed_context(b: binding.IndexedBrief, j: int) -> bool:
    """A detached preamble can qualify the reading on the far side of a comma."""
    note = b.notes[j]
    refs = [p for p in b.literals if p.note == j]
    if not refs:
        return False
    if _transition(b, j) or _within_note(b, j):
        return True
    for previous, ref in zip([None, *refs[:-1]], refs, strict=True):
        start = previous.end if previous else 0
        before = re.sub(r"\s+", "", note[start : ref.start])
        if _SLOT.fullmatch(before):
            continue
        for clause in _DELIM.split(before)[:-1]:
            if not clause or any(m.field in clause for m in b.metrics):
                continue
            if (
                _REPORT_CONTEXT.fullmatch(clause)
                or _WITNESS.fullmatch(clause.removeprefix("现场"))
                or prior._WITNESS.fullmatch(clause)
                or _FRAME.fullmatch(clause)
                or _NEGATIVE_CONTEXT.fullmatch(clause)
                or binding._BATCH.fullmatch(clause)
                or re.fullmatch(r"[vV][0-9]+(?:\.[0-9]+)*", clause)
            ):
                continue
            return False
    return True


def confirmed_vote(b: binding.IndexedBrief) -> str | None:
    """Propose a complete vote only for unique links, never from model text."""
    refs = binding.positions(b)
    if b.contextual and b.retired and not b.anchors and not b.unconfirmed_owner:
        # An ineligible span is never a new reason to ask the model to certify it.
        return ",".join("0" for _ in b.metrics)
    if b.unconfirmed_owner or not refs or not b.anchors:
        return None
    links: set[tuple[int, int, int]] = set()
    by_field: list[list[int]] = [[] for _ in b.metrics]
    for j, note in enumerate(b.notes):
        ordered = _within_note(b, j)
        transition = _transition(b, j)
        for pos, ref in enumerate(refs, 1):
            if ref.note != j or (j, ref.start) in b.retired:
                continue
            eligible = [i for i in range(len(b.metrics)) if binding._in_scope(b, ref, i)]
            if not eligible:
                prefix = _DELIM.split(note[: ref.start])[-1]
                if not _SUPERSEDED.search(prefix):
                    return None
                continue
            if len(eligible) != 1:
                return None
            i = eligible[0]
            if transition:
                if transition != (ref, i):
                    return None
            elif (j, ref.start) in ordered:
                if ordered[j, ref.start] != i:
                    return None
            elif _linked(b, ref, links, frozenset()) != i:
                return None
            links.add((j, ref.start, i))
            by_field[i].append(pos)
    tokens = []
    for i, ids in enumerate(by_field):
        if len(ids) > 1:
            # Contradiction is verifiable. Two identical observations do not
            # authorize choosing one source over the other.
            if len({refs[k - 1].values[i] for k in ids}) < 2:
                return None
            tokens.append("X")
        else:
            tokens.append(str(ids[0]) if ids else "0")
    vote = ",".join(tokens)
    return vote if links and binding.resolve(b, vote) is not None else None
