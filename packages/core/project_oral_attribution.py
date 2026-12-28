"""Retire readings retrospectively attributed to a distinct source or population."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from unicodedata import normalize

if TYPE_CHECKING:
    from packages.core.project_binding import Position

Anchor = tuple[int, int, int]
_PART = re.compile(r"[^,，;；。!！?？\n]+")
_BACK = re.compile(
    r"^(?:(?:刚才|刚刚|方才|先前|前面|上述|上面)(?:我)?(?:说|报|提到|念)?的?)?"
    r"(?:(?:这|那|该|上|前)(?:一)?(?:个|项|笔|条|句|次|份|处|行|格))?"
    r"(?:的)?(?:数字|数据|读数|结果|记录|数值|数)?"
)
_FRAME = re.compile(r"^(?:补充说明|补充|说明|更正|修正|澄清|备注|其实|实际上)[:]?")
_REL = re.compile(
    r"^(?:其实|实际|原来)?(?:仅|只)?(?:来源于|来自|取自|出自|源自|属于|归属|归|是|为|在)"
)
_NEG = re.compile(
    r"不|并非|而非|没有|未|排除|剔除|假如|如果|是否|可能|假设|例如|比如|将要|下(?:轮|次|一项|一条)"
)
# Source classes are independent of the metric name, unit, and reading.
_CLASS = re.compile(
    r"(?:对照|对标|参照|基准|比较)(?:组|队|样本|方案|对象|系统|版本|批次|班|线)"
    r"|(?:演习|演练|拉练|彩排|预演|模拟|仿真|试验|试运行)(?:场景|环境|阶段|期间|中|时)?"
    r"|(?:推算|估算|预估|推测|预测|推演|估测|测算|外推)(?:出来|得到|所得|得出)?"
    r"|(?:单点|分区|局部|小样|子集|抽样|样本|分段)"
)
_OWNER = re.compile(r"^(?:我组|我队|本组|本队|我们)(?:是|为|属于)([一-鿿A-Za-z]{1,8}(?:队|组|班))$")
_SOURCE = re.compile(r"([一-鿿A-Za-z]{1,8}(?:队|组|班))(?:的)?(?:数据|结果|记录|读数|成绩)?$")
_LOCAL = re.compile(r"(?:只|仅)(?:限于?|来自|覆盖|采自|取自|统计|计算|采集|包含|抽取|计入)")
_DENIAL = re.compile(
    r"(?:并非|不属于|不是|不代表|不计入|不能代表|不能算作)"
    r"(?:我们|我组|本组|本队|本轮|全域|整体|全量|正式|最终|实测)"
    r"(?:的)?(?:数据|结果|读数|记录|成绩|实测|验收|统计|范围)?(?:的)?$"
)
_END = re.compile(r"(?:的)?(?:成绩|数据|结果|读数|记录|统计|数值|值|数字|数|报告|样本)?$")


def _fold(text: str) -> str:
    return "".join(normalize("NFKC", text).split())


def _restricted(text: str, owners: set[str], *, explicit: bool) -> bool:
    """Accept a source predicate, not a mention in an unrelated activity."""
    if _DENIAL.fullmatch(text):
        return True
    if not text or _NEG.search(text):
        return False
    if _LOCAL.match(text) and re.search(r"区|站|场|仓|点|线|厂|店|批|样本|分组|子集|部分", text):
        return not re.search(r"全(?:域|部|量|区|场)|所有|整体", text)
    relation = _REL.match(text)
    obj = text[relation.end() :] if relation else text
    if relation and len(owners) == 1 and (m := _SOURCE.fullmatch(obj)):
        if m[1] not in owners and not m[1].startswith(("本", "我", "咱", "全", "我们")):
            return True
    for token in _CLASS.finditer(obj):
        # Only a nominal complement; do not interpret action verbs after it
        # (e.g. a confirmed figure subsequently used to plan a drill).
        if not _END.fullmatch(obj[token.end() :]):
            continue
        lead = obj[: token.start()]
        if not lead or (
            explicit
            and (relation or lead.startswith(("按", "根据", "通过")))
            and re.fullmatch(r"(?:按|用|根据|通过)?[一-鿿A-Za-z]{1,10}", lead)
            and not re.search(r"用于|提供给|参加|支持|完成后|结束后|之后|交给|协助|准备", lead)
        ):
            return True
    return False


def touches(notes: Sequence[str]) -> bool:
    """Conservative shortcut guard, not itself a reason to delete."""
    return any(
        _CLASS.search(s) or _LOCAL.search(s) or _OWNER.search(s) or _DENIAL.search(s)
        for note in notes
        for s in _PART.findall(_fold(note))
    )


def narrow(
    notes: Sequence[str],
    fields: tuple[str, ...],
    refs: Iterable[Position],
    anchors: Iterable[Anchor],
) -> frozenset[Anchor]:
    safe = frozenset(anchors)
    if not safe:
        return safe
    names = tuple(map(_fold, fields))
    spans = tuple(refs)
    parts = [
        (i, m.start(), m.end(), _fold(m[0]))
        for i, note in enumerate(notes)
        for m in _PART.finditer(note)
        if m[0].strip()
    ]
    owners = {m[1] for *_, s in parts if (m := _OWNER.fullmatch(s))}
    denied = set()
    # Index all physical readings, including already rejected ones. Never
    # skip an intervening rejected value to find a more convenient antecedent.
    last = {}
    previous = set()
    for n, a, b, clause in parts:
        positions = {(r.note, r.start) for r in spans if r.note == n and a <= r.start < b}
        if positions or re.search(r"\d", clause):
            previous = {k for k in safe if k[:2] in positions}
            for j, name in enumerate(names):
                matched = {k for k in previous if k[2] == j}
                if matched or name in clause:
                    last[j] = matched
            if len(positions) != 1:
                previous = set()
            continue
        if notes[n][b : b + 1] in ("?", "？"):
            previous = set()
            continue
        raw = _FRAME.sub("", clause)
        # Generic reference to a whole previous note cannot choose among
        # several readings there, even when just one survived screening.
        if previous:
            origin = next(iter(previous))[0]
            if origin != n and (
                origin != n - 1 or len({r.start for r in spans if r.note == origin}) != 1
            ):
                previous = set()
        back = _BACK.match(raw)
        body = raw[back.end() :]
        # Preserve field names that start with a generic reading noun.
        for name in names:
            start = raw.find(name)
            if 0 <= start < back.end() and name:
                body = raw[start:]
                break
        named = [j for j, name in enumerate(names) if name and body.startswith(name)]
        if len(named) == 1:
            j = named[0]
            body = body[len(names[j]) :].removeprefix("的")
            targets = last.get(j, set())
        elif not named and (back.end() or _LOCAL.match(raw) or _DENIAL.fullmatch(raw)):
            targets = previous
        else:
            targets = set()
        if len(targets) == 1 and _restricted(body, owners, explicit=bool(back.end() or named)):
            denied.update(targets)
        previous = set()
    return safe - denied
