"""Optional, context-local check for disconnected support in a calibrated reply."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING

from benchmarks.public_rag.calibrated_reader import CALIBRATED, _response
from packages.knowledge.chain_han import _title
from packages.knowledge.chain_rank import _HAN, _mentions, _normalize, _terms

if TYPE_CHECKING:
    from benchmarks.public_rag.bridge_trial import Passage

BRIDGE = (
    """Silently check the evidence in both directions before choosing a branch.
Start with the named subject and follow explicit relations to the requested property.
Then start at the candidate value: who or what owns it, under which conditions?
The two paths must meet. For each handoff find the same specific name, identifier
or documented equivalence on both sides. Shared topics, dates, units and similar
names do not establish identity. If A selects B and C has the value, you still
need evidence linking B to C. Without it return {"missing":"link"} even if the
value appears verbatim. Never add unrelated citations to fill a gap.
Answer when the chain is complete. One passage can prove several steps or a
direct fact. For a comparison, check each named subject independently.
Keep this check private and follow the output format below.

"""
    + CALIBRATED
)

# Preserve identifiers as units. In particular, AB-17 and AB-18 must not share
# an edge just because the tokenizer split off the same alphabetic prefix.
_CODE = re.compile(
    r"(?<![a-z0-9])(?:[a-z]+[-_]?\d+|\d+[-_]?[a-z]+)(?:[-_][a-z0-9]+)*(?![a-z0-9])",
    re.I,
)
_NAME = re.compile(r"\b[A-Z][a-zA-Z]+\b")
_QUOTED = re.compile(r'["“《「]([^"”》」\n]{2,80})["”》」]')
_SUBJECT = re.compile(
    r"^(?:请问|根据)?(?!哪|什么|如何|多少|谁|请|根据)([\u3400-\u9fff]{2,8}?)(?:的|所|由|在|委托)"
)
_COMPARE = re.compile(
    r"\b(?:compare|both|versus|than|earlier|later|higher|lower|older|younger)\b"
    r"|相比|比较|分别|两者|哪个更|哪个较|谁更|哪一个更"
)
_COMMON = set(
    """the and for from with into was were are has had have its this that their
    which where when what who how does did why whose according please give tell
    list name find compare both between under after before also only same other
    provide identify determine based given using can could would should about
    result final total value number date time year report record data project
    version code team group company used uses use assigned known listed called
    founded established located named registered recorded states shows part
    记录 报告 数据 结果 最终 总计 数量 时间 日期 年度 项目 编号 版本 公司 团队
    使用 采用 负责 对应 该项 名称 显示 根据 其中 属于 分别 确认 登记 计划 方案""".split()
)


def _features(text: str) -> set[str]:
    """Content words, Han bigrams and whole alphanumeric identifiers."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    codes = set(_CODE.findall(folded))
    words = _terms(_normalize(_CODE.sub(" ", folded)))
    return codes | {
        w for w in words - _COMMON if not w.isnumeric() and (len(w) >= 3 or _HAN.fullmatch(w))
    }


def _anchors(question: str) -> set[str]:
    raw = unicodedata.normalize("NFKC", question)
    labels = {*_QUOTED.findall(raw), *_NAME.findall(_CODE.sub(" ", raw))}
    return {
        label
        for label in map(_normalize, labels)
        if label not in _COMMON and _mentions(label, label)
    }


def connected(question: str, passages: Sequence[Passage], indices: tuple[int, ...]) -> bool:
    """Check a parsed answer's zero-based citations, in any order.

    This is a lexical veto, not entailment or scoring. Never use it to turn
    malformed output into a refusal. Only cited titles and bodies can join hops.
    """
    if (
        not question.strip()
        or not indices
        or any(type(i) is not int or not 0 <= i < len(passages) for i in indices)
        or len(set(indices)) != len(indices)
    ):
        return False

    cited = [passages[i] for i in indices]
    texts = [f"{p.title} {p.body}" for p in cited]
    query = _normalize(question)
    targets = _features(question)
    words = [_features(text) for text in texts]
    codes = {t for t in targets if _CODE.fullmatch(t)}
    if not codes.issubset(set.union(*words)):
        return False
    labels = _anchors(question)
    normalized = [_normalize(text) for text in texts]
    named = [
        (codes & words[i]) | {label for label in labels if _mentions(label, text)}
        for i, text in enumerate(normalized)
    ]
    if labels and not any(named):
        return False
    if targets and not any(named) and not any(w & targets for w in words):
        return False
    # An isolated tail often repeats only the requested attribute. Check a
    # leading Han subject when it is explicit, allowing partial name overlap.
    subject = _SUBJECT.match(query)
    if subject and not any(named):
        head = _features(subject[1])
        if head and not any(head & w for w in words):
            return False

    # Never use the question itself as a hub between otherwise unrelated
    # passages. An explicit comparison can have separately grounded branches.
    titles = [_title(p.title) for p in cited]
    bodies = [_normalize(p.body) for p in cited]
    body_words = [_features(p.body) for p in cited]
    for i, title in enumerate(titles):
        if _mentions(title, query) and title not in _COMMON:
            named[i].add(title)

    def linked(i: int, j: int) -> bool:
        # A repeated document heading by itself cannot bind two sections.
        if ((words[i] & words[j]) - targets) & (body_words[i] | body_words[j]):
            return True
        return any(
            titles[a] != titles[b]
            and titles[a] not in _COMMON
            and not _mentions(titles[a], query)
            and _mentions(titles[a], bodies[b])
            for a, b in ((i, j), (j, i))
        )

    remaining = set(range(len(cited)))
    components = []
    while remaining:
        stack = [remaining.pop()]
        anchors = set()
        while stack:
            i = stack.pop()
            anchors.update(named[i])
            neighbours = {j for j in remaining if linked(i, j)}
            remaining -= neighbours
            stack.extend(neighbours)
        components.append(anchors)
    return len(components) == 1 or (
        bool(_COMPARE.search(query))
        and all(components)
        and len(set.union(*components)) >= len(components)
    )


def gate_reply(question: str, passages: Sequence[Passage], reply: str) -> str:
    """Reject disconnected citations only after validating the reader's decision."""
    positions = {p.key: i for i, p in enumerate(passages)}
    if len(positions) != len(passages):
        raise ValueError("Ambiguous visible identifiers")
    parsed, reason = _response(reply, {key: key for key in positions}, True)
    if reason:
        return reply
    indices = tuple(positions[key] for key in parsed["cited_chunk_ids"])
    return reply if connected(question, passages, indices) else '{"missing":"link"}'
