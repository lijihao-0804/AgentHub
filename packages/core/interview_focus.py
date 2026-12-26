"""Select original evidence from one ordered, already admitted project brief."""

import re
import unicodedata

from packages.core.project_evidence import comparison, denies_role, separate_scopes, subjects
from packages.core.project_material import Source
from packages.core.repository_evidence import source_kind

_REVISION = re.compile(
    r"更正|纠正|口误|说错|记错|撤回|收回前|作废|撤销(?:前|上|原|S)|S\d+已?撤销|改口", re.I
)
_LIMIT = re.compile(
    r"(?:我(?!们)|本人)(?:其实|实际(?:上)?)?(?:只|仅)(?:是|做了?)?"
    r"(?:负责|参与|协助|验收|复核|评审|核对|测试|验证|维护|整理|编写|写|做)"
    r"|(?:由|是)(?:同事|他人|其他成员|别人)(?:负责|实现|设计|设置|开发|做)"
)
_ROLE = re.compile(r"负责|参与|设计|开发|实现|编写|搭建|设置|改造|上线|主导|作者|我(?:做|写|改|配)")
_CONTEXT = re.compile(r"^(?:是的|对的?|没错|确实|嗯)[。.!！]?$")
_UNANSWERED = re.compile(r"^(?:没有|不清楚|不知道|还未确认)[。.!！]?$")
_REFERENCE = re.compile(r"(?<![a-z0-9_])s[1-9][0-9]?(?![a-z0-9_])", re.I)
_GENERIC = re.compile(
    r"(?:业务|消息|请求)(?:编号|标识|号|id)|(?:biz|business|msg|message|request)_?id\b|"
    r"本人|团队|同事|负责|参与|实现|代码|项目|记录|补充|更正|测试|用例|断言|预期|"
    r"实际|验证|结果|已经|没有|目前|采用|使用|通过|同一|不同|相同|进行|确认|说明"
)


def _terms(fact: str) -> set[str]:
    text = unicodedata.normalize("NFKC", fact).casefold()
    # Punctuation and boilerplate break phrases. Bare quantities cannot join evidence.
    content = _GENERIC.sub(" ", _REFERENCE.sub(" ", text))
    tokens = set(re.findall(r"[a-z][a-z0-9_]+", content))
    for phrase in re.findall(r"[一-鿿]{2,}", content):
        tokens.update(phrase[i : i + 2] for i in range(len(phrase) - 1))
    return tokens | subjects(text)


def _personal(source: Source) -> bool:
    return source.ownership == "本人" and not source_kind(source)


def _limited(source: Source) -> bool:
    return not source_kind(source) and (
        bool(_LIMIT.search(source.fact))
        or (source.ownership != "团队" and denies_role(source.fact))
    )


def _active(sources: tuple[Source, ...]) -> list[Source]:
    active: list[Source] = []
    for current in sources:
        revised = _REVISION.search(current.fact)
        limited = _limited(current)
        if revised or limited:
            refs: set[str] = set()
            if revised:
                # Keep references to supporting evidence outside the retraction clause.
                for clause in re.split(r"[,，。;；\n]|依据|根据|参照", current.fact):
                    if _REVISION.search(clause):
                        refs.update(ref.upper() for ref in _REFERENCE.findall(clause))
            # An unqualified correction applies to the nearest compatible assertion.
            # A change of remit cannot retract independently supplied code or tests.
            if not refs:
                candidates = [
                    old
                    for old in reversed(active)
                    if not separate_scopes(old.fact, current.fact)
                    and (
                        (_personal(old) and _ROLE.search(old.fact))
                        if limited
                        else old.ownership == current.ownership
                        and source_kind(old) == source_kind(current)
                    )
                ]
                terms = _terms(current.fact)
                related = [old for old in candidates if terms & _terms(old.fact)]
                targets = related or candidates[:1]
                refs = {old.label for old in (targets if limited else targets[:1])}
            active = [old for old in active if old.label not in refs]
        active.append(current)
    return active


def focus(sources: tuple[Source, ...]) -> tuple[Source, ...]:
    """Follow the last answer, then add at most two linked facts in numeric label order."""
    active = _active(sources)
    if not active:
        return ()
    while len(active) > 1 and _CONTEXT.fullmatch(active[-1].fact):
        active.pop()
    terms = {s: _terms(s.fact) for s in active}
    latest = active[-1]

    def overlap(a: Source, b: Source) -> int:
        return len(terms[a] & terms[b])

    # A trailing unrelated repository extract must not displace an answered question.
    if source_kind(latest) and not any(overlap(latest, s) for s in active[:-1]):
        latest = next((s for s in reversed(active) if _personal(s)), latest)
    chosen = [latest]
    while len(chosen) < 3:
        ranks: dict[Source, tuple[bool, int, int, int, int]] = {}
        for index, other in enumerate(active):
            if other in chosen or any(separate_scopes(s.fact, other.fact) for s in chosen):
                continue
            direct = overlap(latest, other)
            linked = max(overlap(s, other) for s in chosen)
            boundary = _limited(other) or bool(_REVISION.search(other.fact))
            # A short answer or missing observation can depend on its immediate context.
            adjacent = index == len(active) - 2 and latest is active[-1]
            contextual = adjacent and (
                _limited(latest)
                or latest.ownership == "待确认"
                or _UNANSWERED.fullmatch(latest.fact)
                or not terms[latest]
            )
            if linked or contextual or (adjacent and boundary):
                # Use the existing polarity, metric and verification signals only
                # for ranking. Never substitute a generated probe for a source.
                priority = max(
                    (pair.priority for s in chosen if (pair := comparison(s, other))),
                    default=0,
                )
                ranks[other] = (boundary, priority, min(direct, 3), linked, index)
        if not ranks:
            break
        chosen.append(max(ranks, key=ranks.__getitem__))
    return tuple(sorted(chosen, key=lambda s: int(s.label[1:])))
