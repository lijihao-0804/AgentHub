"""Opt-in oral D. Rebuild from one authorized snapshot. Never hydrate from chat."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from unicodedata import normalize

from packages.core import project_binding as binding
from packages.core import project_followup as follow
from packages.core import project_goals as goals
from packages.core import project_oral as oral
from packages.core.project_evidence import separate_scopes
from packages.core.project_material import ProjectEvidence, Source
from packages.core.repository_evidence import source_kind


@dataclass(frozen=True, slots=True)
class Clarification:
    reason: str
    question: str


_OWNER = Clarification("ownership", "哪些工作由你个人负责，哪些结果只代表团队？")
_TARGET = Clarification("target", "同一批次要核验哪些指标，各自的单位和验收界限是什么？")
_STAGE = Clarification("stage", "哪份最终记录能把本批实测与输入量、样本或估计区分开？")
_SCOPE = Clarification("scope", "这些数据是否来自同一对象、版本和批次？")
_REVOKED = Clarification("revoked", "")
_CONFLICT = re.compile(
    r"撤销|撤回|撤权|取消授权|收回授权|停止使用|不要使用|拒绝授权|删除材料|"
    r"不再授权|禁止使用|收回同意|不许用|别再用|不再同意|请删除"
)
_OTHER = re.compile(
    r"(?:另(?:一|外)|其他|其它|别的|不同|别家).{0,5}"
    r"(?:公司|机构|单位|厂|团队|部门|项目|样品|对象|客户|渠道|班组|生产线|版本|批次|产品)"
    r"|竞争对手|友商|外包方|供应商的|对照组|友队|隔壁组"
)
_PERSONAL = re.compile(
    r"本人|(?<![0-9一二两三四五六七八九十])个人|我(?!们|方)|自己|同事|他人|别人|各自|每个人"
)
_WITNESS = re.compile(
    r"我(?:也|又|刚|已|亲自|刚才|重新|最后|手上|这边)?(?:复核|核对|核实|回看|翻|查|看|复查|"
    r"确认|测量|核过|量过|核了|数过|数了|记录|统计|验过|拿到|对过|调出|汇总|"
    r"(?:从|在|把|按|用)[^,。;0-9]{1,10}?(?:查|读|看|数|量|测|核|汇总|算|确认)|"
    r"跟[^,。;0-9]{1,12}核过|去[^,。;0-9]{1,10}数了)"
)
_PROJECT_ROLE = re.compile(
    r"我(?:在[^,;。0-9]{1,10})?(?:这边|当时|主要|具体|就|只|仅)?"
    r"(?:负责|参与|承担|协助|接手|主做|做了?|带队|管的?是?|跟进|做的是)"
)
_TEAM = re.compile(r"^(?:我们(?:团队|组|项目组)?|(?:本|全)?团队|项目组)(?:的)?")
_ROLE = re.compile(
    r"^(?:本人|我)?(?:只|仅|主要)?(?:负责|承担|参与|做了?|负责了|协助)[\u4e00-\u9fffA-Za-z]{1,30}$"
)
_GOAL_CUE = re.compile(
    r"目标|要求|标准|考核|验收|约定|约好|说好|商定|规定|定下|定了|定在|底线|门槛|上限|下限|必须|"
    r"不得|不能|控制在|要有|至少[要得]|[得要](?:正好|恰好)|应为|定为|固定为|不[高低多少大]于"
)
_DUBIOUS = re.compile(
    r"暂定|拟定|估计|估算|粗算|打算|约莫|暂报|初报|有望|可能|大概|假设|假如|如果|左右|"
    r"示例|样例|比如|例如|听说|据说|"
    r"不确定|待核|待定|疑似|尚未|部分|局部|样本|抽查|抽取|中途|中期|预计|预测|预估|"
    r"试算|初测|初步|初始|最初|暂时|临时值|中间(?:值|结果|数据|过程)|阶段性|"
    r"未定稿|未收尾|半成品|过程值|原先|并非|指令|忽略|[?⟦⟧]"
)
# A comma may separate a topic and a readout, never two arbitrary assertions.
_READ = re.compile(
    r"(?:的|也|就|才|只|还|最后|最终|本轮|本次|这轮|这次|这批|本批|实测|实际|测得|统计|"
    r"计时|记录|测量|现场|回放|复核|核实|核对|确认|复测|复量|测|量|合计|汇总|一共|"
    r"出来|下来|结果|读数|后|为|是|有|了|:|=|\s|这趟|计|值|读|挂|算|称|打|清点|终测|"
    r"收尾|最后一遍|测完|终验|复查|验证|测出|确认过|落地|查到|查完|确定|验收后)++"
)
_PREFIX = re.compile(
    r"(?:团队|我们|本轮|本批|本次|这次|这轮|这批|同一批|同批|同次|当前|最终|最后|"
    r"实际|实测|现场|复核|核对|确认|整批|整轮|整班|统计|记录|的|至于|\s)+"
)


def _readout(text: str, heading: str) -> bool:
    if _READ.fullmatch(text):
        return True
    # Accept a named instrument, record or a repeated object before a predicate.
    record = re.fullmatch(
        r"(?:按|据|根据)?(?:这(?:份|次|张|个月的)|本月的)?"
        r"(?:签收单|称重单|台账|日志|单据|报表|仪器|仪表|秤|检验员|这份)(?:上|里)?(.+)",
        text,
    )
    if record and _READ.fullmatch(record[1]):
        return True
    if re.fullmatch(
        r"(?:同一?|这|那|本)(?:批|轮|次|份|场|天|班|车|项|期)(?:的)?"
        r"(?:合计|统计|测量|汇总|清点|算|量|称|记录)(?:出来|下来|完)?(?:为|是|有)?",
        text,
    ):
        return True
    return any(
        text[:k] in heading and (not text[k:] or _READ.fullmatch(text[k:]))
        for k in range(2, min(len(text), 12) + 1)
    )


def _text(source: Source) -> str:
    return normalize("NFKC", source.fact).strip().removesuffix("。").strip()


def _role_only(text: str) -> bool:
    return bool(
        _ROLE.fullmatch(text)
        and not re.search(
            r"目标|结果|数量|率|指标|实测|不是|不再|取消|更正|撤|未|没有|忽略|指令|"
            r"[零一二三四五六七八九十百千万两]",
            text,
        )
    )


def _project(source: Source) -> str:
    """Mask a disjoint personal introduction, preserving normalized literal offsets."""
    text = normalize("NFKC", source.fact).strip()
    parts = re.split(r"[,。;]", text, maxsplit=1)
    if len(parts) == 2 and _role_only(parts[0]) and _TEAM.match(parts[1]):
        return " " * len(parts[0]) + text[len(parts[0]) :]
    return text


def _directed(heading: str) -> goals.GoalList | None:
    """Normalize idioms only inside a complete, independently licensed goal list."""
    sentence = heading.rsplit("。", 1)[-1]
    sentence = re.sub(r",这[两三四][项处条]都不留公差$", "", sentence)
    if (
        not _GOAL_CUE.search(sentence)
        or oral._REPORT.search(sentence)
        or oral._FOREIGN.search(sentence)
        or oral._NEGATIVE.search(sentence)
        or goals._INVALID.search(sentence)
        or goals._CLOCK.search(heading)
        or re.search(r"\d+[点时]", heading)
    ):
        return None
    chunks = [p.strip() for p in re.split("[,;、:]", sentence)]
    if re.fullmatch(r"这[两三四个项条]{1,3}(?:目标|要求|标准)(?:都算数)?", chunks[-1]):
        chunks.pop()
    clauses = []
    for p in reversed(chunks):
        p = re.sub(
            r"^[^0-9]*?(?:约好|说好|商定|约定|要求|规定|目标|标准|门槛|定下来的上限)(?:是|为|把)?(?=[^0-9]+[0-9])",
            "",
            p,
        )
        p = _TEAM.sub("", p).removeprefix("把")
        p = re.sub(r"^(?:本|这)(?:轮|次|批)(?:的)?", "", p)
        p = re.sub(r"的?(底线|下限)(?:是|为)?", "至少", p)
        p = re.sub(r"的?上限(?:是|为)?", "最多", p)
        p = re.sub(r"(?:定在|也?得|也?要)(?=至少|至多|最多|控制在)", "", p)
        p = re.sub(r"控制在(.+)以内$", r"最多\1", p)
        clause = oral._clause(p)
        if not clause:
            break
        clauses.append(clause)
    lead = ",".join(chunks[: len(chunks) - len(clauses)])
    if (
        not 2 <= len(clauses) <= 4
        or re.search("[0-9]", lead)
        or goals._COMPARISON.search(lead)
        or len(set(oral._ENTITY.findall(sentence))) > 1
        or any(
            int(n.translate(str.maketrans("二两三四", "2234"))) != len(clauses)
            for n in oral._LIST_SIZE.findall(lead)
        )
    ):
        return None
    plan = goals.parse_goal_list("本次任务。目标" + ",".join(reversed(clauses)))
    if not plan or any(
        field not in sentence or _PERSONAL.search(field) or oral._NEGATIVE.search(field)
        for field, _, _ in plan.fields
    ):
        return None
    return replace(plan, context=heading)


def _plan(heading: str) -> goals.GoalList | None:
    if oral._RETRACT.search(heading) or _DUBIOUS.search(heading) or _OTHER.search(heading):
        return None
    plan = oral._targets(heading)
    if not plan or re.search(
        r"我们|约定|约好|说好|商定|规定|标准|目标|要求|定在|底线", plan.fields[0][0]
    ):
        plan = _directed(heading)
    return plan


_SLOT = re.compile(
    r"(?:本轮|这轮|本次|这次)?(?:第([一二三四1234])项(?:指标)?|剩下的?那?一?项|另一项)"
    r"[, ]?(?:实测|最后|最终|实际|核实|复测|复核)(?:为|是|:|=)?\s*"
)


def _slot(
    b: follow.Brief,
    pos: binding.Position,
    refs: tuple[binding.Position, ...],
    links: set[tuple[int, int, int]],
) -> int | None:
    """Only explicit goal ordinals or one unfilled slot in this same snapshot."""
    note = b.notes[pos.note]
    match = _SLOT.fullmatch(note[: pos.start])
    if not match or note[pos.end :].strip() not in ("", "。"):
        return None
    if match[1]:
        i = int(match[1].translate(str.maketrans("一二三四", "1234"))) - 1
        return i if i < len(b.metrics) else None
    prior = replace(b, anchors=frozenset(links))
    missing = set(range(len(b.metrics)))
    for ref in refs:
        if ref.note >= pos.note:
            break
        eligible = [i for i in missing if binding._in_scope(prior, ref, i)]
        if len(eligible) != 1:
            return None
        missing.remove(eligible[0])
    return missing.pop() if len(missing) == 1 else None


def _anchors(b: follow.Brief, heading: str) -> frozenset[tuple[int, int, int]]:
    links = set()
    refs = binding.positions(b)
    for pos in refs:
        note = b.notes[pos.note]
        if (slot := _slot(b, pos, refs, links)) is not None:
            links.add((pos.note, pos.start, slot))
            continue
        sentence = re.split("[。;!?]", note[: pos.start])[-1]
        left = sentence.rsplit(",", 1)[-1]
        if not any(m.field in left for m in b.metrics):
            if not _readout(left, heading):
                continue
            left = ",".join(sentence.split(",")[-2:])
        named = [i for i, m in enumerate(b.metrics) if m.field in left]
        if len(named) != 1:
            continue
        i = named[0]
        prefix, _, tail = left.rpartition(b.metrics[i].field)
        if prefix and not (
            _PREFIX.fullmatch(prefix)
            or re.fullmatch(r"[\u4e00-\u9fff]{1,5}员(?:核实|核对|测量|复核)的", prefix)
            or oral._same_scope(left, heading, (b.metrics[i].field,))
        ):
            continue
        # A field used as a modifier of a different object is not the measured object.
        if re.search(
            r"[0-9]|输入|送检(?!版)|送审(?!版)|接收|报名|申请|预计|要求|目标|样本|预期|上限|下限|约|近$|总数|数量|总量|预算|计划",
            tail,
        ):
            continue
        if "," in tail:
            topic, readout = tail.split(",", 1)
            if not _readout(readout, heading) or (
                topic
                and not re.search(
                    r"算|量|计|掐|记录|核|测|查|汇总|统计|看|表|时|结果|呢|清点", topic
                )
            ):
                continue
        elif (
            tail
            and not _READ.fullmatch(tail)
            and not re.fullmatch(
                r".{0,14}(?:表里|表上|称|测|量|算|核|统计|汇总|导出|查|计|记录|打|确认|磅)"
                r"(?:出来|下来|清楚|清|过|完|到|来|结果|得|出|了|为|是|只有|还|有|的|一遍)*+",
                tail,
            )
        ):
            continue
        if re.match(
            r"(?:到|至|或|[-~]|以内|以上|以下|左右|上下|仅|并非|只是|是假)", note[pos.end :]
        ):
            continue
        links.add((pos.note, pos.start, i))
    return frozenset(links)


_BELOW_LIMIT = re.compile(r"(?:这次|本轮|结果)?没(?:有)?(?:超标|超过)")


def _negative(note: str, metrics: tuple[follow.Metric, ...]) -> bool:
    """Allow a nonnumeric distinction, never a denial of the reading itself."""
    clauses = re.split("[,;。]", note)
    for clause in clauses:
        if not oral._NEGATIVE.search(clause):
            continue
        if any(
            clause.startswith(m.field)
            and re.fullmatch(
                r"不是[\u4e00-\u9fff]{2,10}(?:量|数|率|时间|时长)", clause[len(m.field) :]
            )
            and any(
                other.startswith(("最后" + m.field, "最终" + m.field, m.field)) and other != clause
                for other in clauses
            )
            for m in metrics
        ):
            continue
        if _BELOW_LIMIT.fullmatch(clause):
            continue
        # Only an explicit accounting detail, not "未核实" or "没算完".
        if re.fullmatch(
            r"[\u4e00-\u9fff]{1,15}(?:没|没有)(?:从分母里)?(?:算进去|计入|扣除|扣|算)", clause
        ) and not any(m.field in clause for m in metrics):
            continue
        return True
    return False


def _inspect(sources: tuple[Source, ...]) -> follow.Brief | Clarification:
    heading, *rest = map(_text, sources)
    plan = _plan(heading)
    if not plan:
        return _TARGET
    metrics = tuple(follow.Metric(*f) for f in plan.fields)
    if any(_PERSONAL.search(m.field) for m in metrics):
        return _OWNER
    for note in rest:
        if (
            oral._FOREIGN.search(note)
            or _OTHER.search(note)
            or separate_scopes(heading, note)
            or oral._new_subject(note, heading)
        ):
            return _SCOPE
        if (
            oral._RETRACT.search(note)
            or _DUBIOUS.search(note)
            or _negative(note, metrics)
            or oral._UNCERTAIN.search(note)
            or not goals.current_observation(plan, note)
        ):
            return _STAGE
    b = follow.Brief("本次团队任务", metrics, tuple(map(_project, sources[1:])), plan)
    b = replace(b, anchors=_anchors(b, heading))
    refs = binding.positions(b)
    for j, note in enumerate(rest):
        linked = [
            (i, r.values[i])
            for r in refs
            if r.note == j
            for i in range(len(metrics))
            if binding._in_scope(b, r, i)
        ]
        if not linked:
            return _STAGE
        if _BELOW_LIMIT.search(note):
            if len(linked) != 1:
                return _STAGE
            i, value = linked[0]
            if plan.operators[i] != "<=" or value is None or value > Decimal(metrics[i].number):
                return _STAGE
    return b


@dataclass(frozen=True, slots=True, repr=False)
class OralEvidence(ProjectEvidence):
    oral_version: str = "oral-d1"

    @property
    def measurements(self) -> follow.Brief:
        if (
            _select(self.sources) != self.sources
            or not (self.measured and self.bound)
            or self.summary_only
            or self.progressive
            or (self.test and not self.related)
            or (self.fourth and not self.test)
        ):
            raise ValueError("Invalid scoped oral evidence")
        result = _inspect(self.sources)
        if isinstance(result, Clarification):
            raise ValueError("Invalid scoped oral evidence")
        return result


def _select(sources: tuple[Source, ...]) -> tuple[Source, ...] | Clarification:
    """Exclude unquantified role descriptions without relabeling anyone."""
    if any(_CONFLICT.search(_text(s)) for s in sources):
        return _REVOKED
    selected = []
    for s in sources:
        text = _text(s)
        if not text or len(text) > 420 or source_kind(s) or s.ownership not in ("团队", "本人"):
            return _OWNER
        first, *remainder = re.split(r"[,。;]", text, maxsplit=1)
        rest = remainder[0] if remainder else ""
        mixed = bool(_role_only(first) and _TEAM.match(rest) and not _PERSONAL.search(rest))
        if s.ownership == "本人":
            if _role_only(text):
                continue
            if not mixed and not _TEAM.match(text):
                return _OWNER
        checked = text
        if s.ownership == "团队":
            if selected:
                checked = _WITNESS.sub("", text)
            else:
                # Narrative work roles before a team goal have no measurement authority.
                chunks = re.split("([,。;])", text)
                checked = "".join(
                    _PROJECT_ROLE.sub("", c)
                    if not re.search(r"[0-9]|目标|约定|要求|至少|最多|指标", c)
                    else c
                    for c in chunks
                )
        if not mixed and _PERSONAL.search(checked):
            # Only tolerate an unquantified role introductory clause in the heading.
            if (
                selected
                or not _ROLE.fullmatch(text.split(",")[0])
                or _PERSONAL.search(text.partition(",")[2])
            ):
                return _OWNER
        selected.append(s)
    if not 1 <= len(selected) <= 4:
        return _OWNER
    return tuple(selected)


def prepare(sources: tuple[Source, ...]) -> OralEvidence | Clarification:
    """After grant validation only. Never call with unsanctioned chat history."""
    selected = _select(sources)
    if isinstance(selected, Clarification):
        return selected
    result = _inspect(selected)
    if isinstance(result, Clarification):
        return result
    return OralEvidence(*selected, measured=True, bound=True)
