"""Carry scope qualifiers across a whole signed oral brief.

Normalize only discourse boundaries. Values, direction and the source offsets
of surviving measurements must always come from the signed utterance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from unicodedata import normalize

from packages.core import project_binding as binding
from packages.core import project_observation_scope as provenance
from packages.core import project_oral_generalization as prior
from packages.core import project_oral_index as idx
from packages.core.project_material import ProjectEvidence, Source
from packages.core.project_oral_observations import confirmed_vote
from packages.core.repository_evidence import source_kind

# Earlier sentences may set the owner or sampling frame for all later numbers.
# Do not infer a team-wide outcome from a source label alone.
_FOREIGN_EVIDENCE = re.compile(
    r"(?:不属于|不能(?:算|记|归|计入)|不应(?:算|记|归|计入)|并非|不归|不是)"
    r".{0,6}(?:我们|本组|本团队|我方|这次|这批|本批|本项目|该项目)"
    r"|(?:外部|合作|协作|兄弟|外协|对照|第三方|外包|其他|另一|别的|对方|供应)"
    r"(?:方|公司|单位|团队|机构|部门|组|站点|项目|班组|厂家|商)?"
    r"(?:提供|交来|统计|采集|上报|提交|记录|出具|给|做|测|报)?的?"
    r"(?:实测|测量|读数|结果|日志|统计|样本|数据|指标|数字|成绩|记录|报告|报表|登记)"
)
_FRACTIONAL = re.compile(
    r"(?:不是|并非|不代表|不涵盖|未涵盖|不能代表|不能算|不能当|不包括|没有覆盖|未覆盖|并不覆盖)"
    r"(?:整个|全部|本次|本批|这批|本组|实际|本轮|是|作|的){0,4}"
    r"(?:全体|总体|整批|全部|全量|整体|全场|全程|全线|本批|所有|完整|全班)"
    r"|(?:只|仅|光)(?:是|取自|包括|代表|看|算|抽取|取了|抽了|测了|涵盖|覆盖|针对|统计|抽查|抽检|适用|涉及|有|限于|含|算了){0,4}"
    r"(?:了|其中|本批|一个|前面|后面|这批|的|所取|到){0,4}"
    r"(?:样本|抽样|局部|部分|一部分|半数|一半|子集|子样本|前半|后半|若干|头一|一小批)"
    r"|(?:只|仅)(?:抽查|覆盖|代表|适用于|统计|涵盖)(?:了)?(?:前|后|第)?[0-9零一二三四五六七八九十百两]+"
    r"|(?:样本|抽检|局部)(?:值|数据|读数|统计)?(?:不能|不可|不得|不宜)(?:代表|推算|外推)"
)
_NO_LONGER = re.compile(
    r"已经?取消|不再有效|不再适用|不再按|另行约定|失效|已撤|被取代|改为|变更|废止"
)
_TIME = r"(?:当日|当天|当班|本班|这班|本日|当晚|本轮|这轮|本次|这次|本期|这期|本批|这批)"
_PREFIX = re.compile(
    rf"(?P<cue>约好|约定|原定|目标是|要求|预期|标准是|规定|定下|希望|考核){_TIME}(?:的)?"
)
_RECORD = re.compile(
    rf"(?:我们|本组|团队)?{_TIME}?(?:的)?(?:最后|最终|正式)(?:一[份张次])?"
    r"(?:验收|统计|交接|原始|复核|测量)?(?:表|表上|表格|单据|记录|报告|记录里|记录上)(?:显示|上写着)?"
    rf"|(?:我|我们|本组|团队)?(?:已|又|重新)?(?:复核|核对|检查|查看|查阅|确认|看过)(?:过|了)?"
    rf"{_TIME}(?:的)?(?:验收|交接|原始|测量|统计)?(?:日志|报告|单据|记录|表|表格|台账)"
)
_RETRACT = re.compile(
    r"(?:^|(?<=[,;。]))(?P<clause>(?:我)?(?:刚才|刚刚|之前|前面)?(?:曾|刚)?(?:说|写|记|报)(?:的)?"
    r"(?P<field>[A-Za-z\u4e00-\u9fff]{2,16}?)(?:是|为|有)?\s*"
    rf"{idx._NUMBER}\s*(?P<unit>[A-Za-z%\u4e00-\u9fff]{{1,5}}?)"
    r"(?:,\s*)?(?:不对|有误|错误|是错的))[,;。]"
    rf"(?=(?:实际|最终|实测|应是|正确的是)(?P=field)(?:是|为|有)?\s*{idx._NUMBER}\s*(?P=unit)(?:[,;。!]|$))"
)


# A provenance disclaimer must apply to a whole statement. Ignore it only
# when the foreign data is explicitly excluded and our own data is selected.
_EXTERNAL_PARTY = (
    r"(?:外部|外协|外包|合作|第三方|协作|邻|外|隔壁|别|另)"
    r"(?:商|站|组|队|馆|仓|班|院|团队|单位|部门|公司|机构|方)?"
)
_EXCLUSION = re.compile(
    r"(?:^|(?<=[。;!\n]))"
    rf"(?:(?:我们|本组|本团队|我方)?(?:没用|不使用|不用|没采用|未使用|排除|剔除)"
    rf"{_EXTERNAL_PARTY}的?(?:读数|数据|结果|记录)|"
    rf"{_EXTERNAL_PARTY}的?(?:读数|数据|结果|记录)(?:未计入|不在内|不算|已剔除))[,;]"
    r"(?:只用|仅用|只报|仅统计|以下是|只采用)(?:本组|我们组|组内|团队|本团队|我方)的?(?:读数|数据|结果|实测|记录)(?=[。;!]|$)"
)
_PROVENANCE = re.compile(
    rf"{_EXTERNAL_PARTY}(?:的)?(?:报|提供|提交|整理|汇总|给|记录|测|出具|上报)(?:了|的|过|$)"
    rf"|{_EXTERNAL_PARTY}的(?:清单|原始表|表格|记录|底单|报告|明细|结果|读数|数字|数据)"
    r"|(?:与|跟)(?:本组|我们|我组|我方|本团队)无关"
    r"|(?:来自|属于|出自)(?:其他|别的|外地|外部|邻|隔壁|另一|供应|承运|外包|第三方)"
)
_PARTIAL_SERIES = re.compile(
    r"(?:只|仅)(?:覆盖|统计|涵盖|录入|核实|拿到|收集)(?:了)?[^,;。]{1,9}[,;。]?(?:不含|不包括|其余|剩下|另|还有|[^,;。]{0,5}还没)"
    r"|不能代表整(?:月|日|周|年|季|个|体|批|班)"
)


def _source_text(text: str) -> str:
    # Use a non-space delimiter so that stripping whitespace downstream
    # preserves the offsets of the reported numbers.
    return _EXCLUSION.sub(lambda m: "。" * len(m[0]), normalize("NFKC", text))


def _join_goals(text: str) -> str:
    """Keep original ordinal positions across pauses in a list of bounds."""
    pieces = text.split("。")
    for i, piece in enumerate(pieces[:-1]):
        if re.search(idx._NUMBER, piece) and (
            re.search(rf"{idx._UP}|{idx._DOWN}|{idx._EXACT}|(?:以[上下内]|封顶|保底|起码)", piece)
            or idx._metric(idx._BREAK.split(piece)[-1], True)
        ):
            return "。".join([*pieces[:i], ",".join(pieces[i:]).rstrip(",")])
    return text


def screen(sources: tuple[Source, ...]) -> prior.Clarification | None:
    texts = tuple(re.sub(r"\s+", "", normalize("NFKC", s.fact)) for s in sources)
    # Review the whole grant for withdrawal before returning any softer reason.
    if any(
        provenance.withdrawn(t)
        or prior._CONFLICT.search(t)
        or re.search("未授权|不授权|不允许使用|拒绝使用|不许使用", t)
        for t in texts
    ):
        return prior._REVOKED
    if all(s.ownership == "团队" for s in sources):
        texts = tuple(provenance.custody(t) for t in texts)
    texts = tuple(_source_text(t) for t in texts)
    if any(idx._SUSPEND.search(t) for t in texts):
        return prior._SCOPE
    frames = {m[0][-1] for text in texts for m in re.finditer(_TIME, text)}
    if "天" in frames:
        frames.discard("天")
        frames.add("日")
    if len(frames - {"次", "轮", "期", "批"}) > 1:
        return prior._SCOPE
    for text in texts:
        if (
            _PROVENANCE.search(text)
            or _FOREIGN_EVIDENCE.search(text)
            or idx._OWNER_DOUBT.search(text)
        ):
            return prior._OWNER
        if _FRACTIONAL.search(text) or _PARTIAL_SERIES.search(text) or _NO_LONGER.search(text):
            return prior._SCOPE
        if idx._PENDING.search(text):
            return prior._STAGE
    return None


def _heading(raw: str) -> str:
    # Preserve explicit "original" criteria as a comparison baseline only.
    value = _join_goals(_source_text(raw))
    if "原定" in value and re.search(
        "改|调整|另定|之前|原来|后来|上次|上轮|不必|不用|无需|不再|临时", value
    ):
        return value

    def repl(match):
        cue = match["cue"]
        return ("约定" if cue == "原定" else cue).ljust(len(match[0]))

    return _PREFIX.sub(repl, value)


def _reading(raw: str, fields: dict[str, str]) -> str:
    text = _source_text(raw).strip()
    spans = []
    for c in re.finditer(r"[^,;。]+(?=[,;。])", text):
        if _RECORD.fullmatch(re.sub(r"\s+", "", c[0])):
            spans.append(c.span())
    for m in _RETRACT.finditer(text):
        if fields.get(m["field"]) == m["unit"]:
            spans.append(m.span("clause"))
    for start, end in sorted(spans, reverse=True):
        # Existing frame and correction positions no longer license values.
        # Leave the delimiter and normalized offsets of all other spans intact.
        text = text[:start] + ",".ljust(end - start) + text[end:]
    return text


def _resolve(sources):
    if not 1 <= len(sources) <= 4 or any(source_kind(s) for s in sources):
        return prior._SCOPE
    if rejected := screen(sources):
        return rejected
    if all(s.ownership == "团队" for s in sources):
        sources = tuple(replace(s, fact=provenance.custody(s.fact)) for s in sources)
    heading = _heading(sources[0].fact)
    plan = idx._plan(heading)
    if not plan:
        if heading != _source_text(sources[0].fact).rstrip("。") and "," in heading:
            # Never fall back to a parser that would drop a leading target.
            clean = (replace(sources[0], fact=heading), *sources[1:])
            return idx.prepare_confirmed(clean)
        return idx.prepare_confirmed(sources)
    fields = {f[0]: f[2] for f in plan.fields}
    clean = (
        replace(sources[0], fact=heading),
        *(replace(s, fact=_reading(s.fact, fields)) for s in sources[1:]),
    )
    return idx.prepare_confirmed(clean)


@dataclass(frozen=True, slots=True, repr=False)
class ScopedBrief(ProjectEvidence):
    revision: str = "qualifiers-v1"

    @property
    def measurements(self) -> binding.IndexedBrief:
        if (
            self.revision != "qualifiers-v1"
            or not (self.measured and self.bound)
            or self.progressive
            or self.summary_only
        ):
            raise ValueError("Invalid scoped oral evidence")
        result = _resolve(self.sources)
        if isinstance(result, prior.Clarification):
            raise ValueError("Scope requires confirmation")
        b = result.measurements
        if b.anchors is None:
            return b
        anchors = provenance.screen_anchors(
            _source_text(self.sources[0].fact), b.notes, b.metrics, b.literals, b.anchors
        )
        # Drop only positions whose last licensed field was disqualified.
        retired = frozenset(p[:2] for p in b.anchors) - frozenset(p[:2] for p in anchors)
        return replace(b, anchors=anchors, contextual=True, retired=retired)


def prepare(sources):
    if len(sources) > 4:
        return prior._SCOPE
    if any(provenance.withdrawn(s.fact) for s in sources):
        return prior._REVOKED
    selected = idx._selected(sources)
    if isinstance(selected, prior.Clarification):
        return selected
    if blocked := screen(sources):
        return blocked
    result = _resolve(selected)
    if isinstance(result, prior.Clarification):
        return result
    return ScopedBrief(*selected, measured=True, bound=True)


def choose(brief: binding.IndexedBrief, draft: str) -> str:
    """Only accept exact positions, including for an evidence-bound assistant."""
    vote = confirmed_vote(brief)
    return vote if vote is not None else draft


def focus_for(brief: binding.IndexedBrief, draft: str) -> binding.Focus:
    vote = choose(brief, draft)
    results = binding.resolve(brief, vote)
    if results and "X" in results:
        return binding.Focus(results.index("X"), "reconcile", "A")
    return binding.next_focus(brief, vote)


def clarification(reason: str, variant: int) -> str:
    options = {
        "ownership": (
            prior._OWNER.question,
            "你能把自己核验过的部分和团队报告的部分分别说清楚吗？",
        ),
        "target": (prior._TARGET.question, "实际核对时以哪一版要求为准，指标怎样算达标？"),
        "stage": (prior._STAGE.question, "对应这次目标，有哪些已经复核的实测记录？"),
        "scope": (prior._SCOPE.question, "统计范围、样本和时间窗口怎样才能跟目标口径对上？"),
    }
    return options[reason][variant]


def project(sources: tuple[Source, ...]) -> ProjectEvidence:
    """Only scope a quantitative discussion. Preserve other project features."""
    from packages.core.project_material import ClarifyingEvidence, select_evidence

    warning = screen(sources)
    if warning == prior._REVOKED:
        raise ValueError("Withdrawn project material")
    if not any(
        (prior._GOAL_CUE.search(raw) or idx._BOUND.search(raw)) and re.search(idx._NUMBER, raw)
        for raw in (normalize("NFKC", s.fact) for s in sources)
    ):
        return select_evidence(sources)
    verdict = prepare(sources) if len(sources) <= 4 else prior._SCOPE
    if isinstance(verdict, prior.Clarification):
        return ClarifyingEvidence(*sources[:4], reason=verdict.reason)
    return verdict
