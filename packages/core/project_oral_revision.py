"""Subtract superseded oral measurements from already screened anchors.

Offsets always refer to the caller's notes. No inference here licenses a new
measurement, performs conversion, or overrides a previous source/scope veto.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from unicodedata import normalize

from packages.core import project_oral_attribution as attribution

if TYPE_CHECKING:
    from packages.core.project_binding import Position

Anchor = tuple[int, int, int]
_CUE = re.compile(
    r"修订|修正|更正|订正|改正|改写|改口|纠正|校正|勘误|纠错|改报|改填|"
    r"(?:调整|更新|改)(?=为|成|到)|应改|口误|(?:说|读|写|录|报|记|填|算|抄)错(?:了)?|作废|有误"
)
_PART = re.compile(r"[^，,。；;！!？?\n]+")
_NUMBER = re.compile(r"[0-9零〇一二两三四五六七八九十百千万]")
_LINK = re.compile(r"^(?:后|了|一下|的是|实际|最终|为|成|到|应为|应该是|是|:|把|将|的)*")
_POINT = re.compile(
    r"(?:我|把|将|刚才|刚|上次|之前|前面|上面|说的|报的|提到的|的|原来|原先|"
    r"(?:这|那|该|上|前)(?:一)?(?:笔|项|条|个|次|句|处|组|份)|数值|读数|数据|数字|值|它)*+"
)
_LOCAL = re.compile(
    r"(?:本组|本队|我组|我们|本团队|我方|本次|本轮|实测|实际|最终|核实后|复核后|"
    r"把|将|原先|之前|刚才|刚刚|上次|前面|报的|说的|原来|的|确认|正式|上一条|上条|刚报的)*"
)
_UNCERTAIN = re.compile(
    r"不|没|未|待|若|假如|如果|假设|拟|可能|"
    r"计划|预计|打算|建议|预估|准备|是否|以为|暂定|大概|比如|例如"
)


def _compact(text: str) -> str:
    return "".join(normalize("NFKC", text).split())


def touches(notes: Sequence[str]) -> bool:
    """A conservative bypass for shortcuts. True does not mean a change is valid."""
    return attribution.touches(notes) or any(_CUE.search(_compact(note)) for note in notes)


def _named(text: str, names: tuple[str, ...]) -> int | None:
    """Only a complete field with a local, unqualified introducer can bind."""
    hits = [
        j
        for j, name in enumerate(names)
        if name and text.endswith(name) and _LOCAL.fullmatch(text[: -len(name)])
    ]
    return hits[0] if len(hits) == 1 else None


def _revisions(
    notes: Sequence[str],
    fields: tuple[str, ...],
    refs: Iterable[Position],
    anchors: Iterable[Anchor],
) -> frozenset[Anchor]:
    """Filter (note, original start, field index) triples. Never add or move one."""
    keep = set(anchors)
    if not keep or not any(_CUE.search(_compact(note)) for note in notes):
        return frozenset(keep)
    names = tuple(map(_compact, fields))
    spans = {(r.note, r.start): r for r in refs}
    parts = [
        (n, m.start(), m.end())
        for n, text in enumerate(notes)
        for m in _PART.finditer(text)
        if m[0].strip()
    ]

    def inside(key, part):
        return key[0] == part[0] and part[1] <= key[1] < part[2]

    def fragment(part):
        n, a, b = part
        return _compact(notes[n][a:b])

    for i, part in enumerate(parts):
        n, a, _ = part
        text = fragment(part)
        cue = _CUE.search(text)
        if not cue or text[cue.end() :].startswith(("版", "稿", "记录表")):
            continue
        # Compare compact string lengths only within this clause. Never use a
        # normalized index to slice a source or construct an output anchor.
        here = {k for k in keep if inside(k, part)}
        left = {k for k in here if len(_compact(notes[n][a : k[1]])) <= cue.start()}
        new = here - left
        prefix = text[: cue.start()]
        suffix = _LINK.sub("", text[cue.end() :])
        # A bare introduction may refer to a different field in the next clause.
        detached = False
        if not suffix and i + 1 < len(parts) and not _CUE.search(fragment(parts[i + 1])):
            candidate = fragment(parts[i + 1])
            # A fresh independent measurement is not a continuation.
            if re.match(r"^(?:应为|应该是|改为|为|是|实际为|正确的是|最终为|\d)", candidate) or (
                not prefix and any(candidate.startswith(f) for f in names)
            ):
                suffix = _LINK.sub("", candidate)
                new = {k for k in keep if inside(k, parts[i + 1])}
            elif (
                not prefix and _NUMBER.search(candidate) and cue[0] not in {"作废", "有误", "口误"}
            ):
                detached = True
                new = {k for k in keep if inside(k, parts[i + 1])}
        rhs = _NUMBER.split(suffix, 1)[0].rstrip(":")
        rhs = re.sub(r"(?:应为|应该是|为|是|改为|改成|实际为|最终为)$", "", rhs)
        subject = _named(prefix, names)
        target = _named(rhs, names) if rhs else None
        context = text
        for name in names:
            context = context.replace(name, "")
        blocked = detached or bool(_UNCERTAIN.search(context) or _CUE.search(text[cue.end() :]))
        if left:
            # An explicitly repeated old value may occur before the verb.
            first = min(k[1] for k in left)
            label = _compact(notes[n][a:first]).removesuffix("从").removesuffix("为")
            subject = _named(label, names)
            blocked |= len(left) != 1 or subject not in {k[2] for k in left}
        elif subject is None:
            if not _POINT.fullmatch(prefix):
                blocked = True
            elif target is not None:
                subject = target
            elif i and not rhs:
                prev = parts[i - 1]
                prior = [k for k in spans if inside(k, prev)]
                # Avoid guessing between several fields in the preceding record.
                competing = prev[0] != n and any(
                    key[0] == prev[0] and not inside(key, prev) for key in spans
                )
                if len(prior) == 1 and not competing:
                    p = prior[0]
                    label = (
                        _compact(notes[p[0]][prev[1] : p[1]]).removesuffix("为").removesuffix("是")
                    )
                    subject = _named(label, names)
        if blocked or subject is None or (target is not None and target != subject):
            keep.difference_update(new)
            continue
        previous = {k for k in keep if k[2] == subject and (k[:2] < (n, a) or k in left)}
        if len(previous) > 1:
            # Do not resolve competing readings by chronological order.
            keep.difference_update(new)
            continue
        if rhs and target is None:
            keep.difference_update(new)
            continue
        keep.difference_update(previous)
        # The replacement might have no Position at all (wrong dimension).
        # In particular never let a matching unit move it to another field.
        valid = {
            k
            for k in new
            if k[2] == subject
            and k[:2] in spans
            and subject < len(spans[k[:2]].values)
            and spans[k[:2]].values[subject] is not None
        }
        if len(valid) != 1:
            valid.clear()
        keep.difference_update(new - valid)
    return frozenset(keep)


def retire(
    notes: Sequence[str],
    fields: tuple[str, ...],
    refs: Iterable[Position],
    anchors: Iterable[Anchor],
) -> frozenset[Anchor]:
    refs = tuple(refs)
    safe = _revisions(notes, fields, refs, anchors)
    return attribution.narrow(notes, fields, refs, safe)
