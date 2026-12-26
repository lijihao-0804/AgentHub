"""Bounded extractive closure over one caller-authorized event view only."""

import re
import unicodedata
from collections.abc import Callable

from packages.agent_runtime.context.evidence_focus import choose, codes
from scripts.ctx46_bridge import supplement

_QUOTED = re.compile(r"""[“「『《"']([^“”「」『』《》"'，。;!?\n]{2,24})[”」』》"']""")
_NAME = re.compile(
    r"(?:又称|别名为?|简称|名为|称为|指向|对应|绑定|映射到|记作|标为|代号为?|是|为|[:=])"
    r"([一-鿿]{2,8}|[a-z][a-z_-]{2,23})(?=$|[，,。;.!?、\s])"
)
_TIME = re.compile(r"[零〇一二三四五六七八九十百两年月日时分秒周星期上下昨今明前后天早晚午]+")
_WORD = re.compile(r"[a-z0-9]+(?:[-_/][a-z0-9]+)*|[一-鿿]{2,}")


def _normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _names(text):
    names = set(_QUOTED.findall(text)) | set(_NAME.findall(text))
    names.update(_ROLE_NAME.findall(text))
    return {
        name
        for name in names
        if _WORD.search(name) and not _TIME.fullmatch(name) and not name.isdecimal()
    }


def _mentions(text, name):
    if name.isascii():
        return re.search(r"(?<![a-z0-9_/-])" + re.escape(name) + r"(?![a-z0-9_/-])", text)
    return name in text


def _linked(text, name):
    """Require a named value or a lookup boundary, not an arbitrary substring."""
    if not _mentions(text, name):
        return False
    return bool(
        re.search(
            r"(?:^|[，,。;.!?、\s]|[“「『《]|对应|指向|绑定|称为|是|为|[:=])"
            + re.escape(name)
            + r"(?=$|[，,。;.!?、\s]|[”」』》]|对应|指向|绑定|的|是|为|在|归|[:=])",
            text,
        )
    )


# Cross-code links need a local relation on both ends. A reference can
# point to a definition in either chronological direction.
_REL = r"(?:对应|指向|绑定|映射到|引用|选用|使用|关联|归属|归入|采用|指定|连接|链接到|隶属|挂接)"
_DEF = r"(?:别名|名称|全称|简称|名为|命名为|又称|称为|标为|代号|编号|编码|代码|标识|索引|键)"
_ROLE_NAME = re.compile(
    rf"(?:{_REL}|{_DEF})\s*(?:为|是|[:=])?\s*"
    r"([一-鿿]{2,12}|[a-z][a-z_-]{3,23})(?=$|[，,。;.!?、\s])"
)
_GENERIC = re.compile(
    r"(?:默认|通用|公共|普通|统一|常规|标准|相同|其他|未知|临时|测试|示例|全局|共用|共享|"
    r"时间|日期|今天|昨天|明天|本周|本月|上周|下周|季度|周末|星期|[0-9〇一二三四五六七八九十]+[年月日号时分秒])"
    r"|^(?:default|common|general|test|sample|unknown|public|normal|today|tomorrow)$"
)
_CLAUSE = re.compile(r"[。;!?\n]")


def _relation(text, code, name):
    """Classify a lexical edge, never the truth or permission of a record."""
    token = re.escape(name)
    ident = r"(?<![a-z0-9_/-])" + re.escape(code) + r"(?![a-z0-9_/-])"
    quoted = rf"""[“「『《"']{token}[”」』》"']"""
    value = rf"(?:{quoted}|{token}(?![a-z0-9_/-]))"
    subject = rf"(?<![一-鿿a-z0-9_/-]){value}"
    sep = r"\s*(?:的)?\s*"
    join = r"\s*(?:为|是|[:=])?\s*"
    for clause in _CLAUSE.split(text):
        if name not in clause or not re.search(ident, clause):
            continue
        if re.search(
            rf"(?:{ident}{sep}{_DEF}{join}{value}|{subject}{sep}{_DEF}{join}{ident})", clause
        ):
            return "definition"
        if re.search(
            rf"(?:{subject}{sep}{_REL}{join}{ident}|{ident}{sep}{_REL}{join}{value})", clause
        ):
            return "mapping"
        if re.search(rf"{_REL}{join}{value}", clause):
            return "reference"
        if re.search(rf"{ident}{sep}{quoted}|{quoted}{sep}{ident}", clause):
            return "quoted"
    return None


def _attributed(text, code, name):
    """A named value in a single entity's statement, not a background mention.

    The caller has already established unique ownership of the code on
    this record. A relationship can be a nominal phrase as well as a
    verb, e.g. an address field in a form. Preserve both source records
    for the reader to assess. No alias becomes an authority predicate.
    """
    for clause in _CLAUSE.split(text):
        if code not in codes(clause) or name not in _QUOTED.findall(clause):
            continue
        if re.search(r"背景|提到|提及|仅供|示例|举例|无关|比喻|例如|不属于|并非|否认|同名", clause):
            continue
        if any(other != name for other in _QUOTED.findall(clause)):
            continue
        if re.search(
            r"[一-鿿]{1,16}[：:=为是]?\s*[“「『《\"']|[”」』》\"']\s*[一-鿿]|[：:=]\s*[“「『《\"']",
            clause,
        ):
            return True
    return False


def _cross_links(texts, keys, anchors, names, root):
    if len(root) != 1:
        return set()
    code = next(iter(root))
    edges = set()
    for name in set().union(*names):
        if not re.fullmatch(r"[一-鿿]{2,12}|[a-z][a-z_-]{3,23}", name):
            continue
        if _TIME.fullmatch(name) or _GENERIC.search(name):
            continue
        hits = [i for i, text in enumerate(texts) if _mentions(text, name)]
        if len(hits) != 2 or len(anchors.intersection(hits)) != 1:
            continue
        a, b = hits if hits[0] in anchors else hits[::-1]
        if len(keys[b]) != 1 or keys[b] == root:
            continue
        other = next(iter(keys[b]))
        if code.startswith(other) or other.startswith(code):
            continue
        left = _relation(texts[a], code, name)
        right = _relation(texts[b], other, name)
        if (
            _attributed(texts[a], code, name)
            and _attributed(texts[b], other, name)
            and not left == right == "definition"
        ):
            edges.add(b)
            continue
        if not left or not right or not {left, right}.intersection({"mapping", "definition"}):
            continue
        if left == right == "definition":
            continue
        edges.add(b)
    return edges


def select(
    events: list[dict], *, target: str, question: str, fits: Callable[[list[dict]], bool]
) -> list[dict]:
    """Preserve the entire resolved proposal. Links affect retrieval only."""
    ids = [e["id"] for e in events]
    if any(type(k) is not str or not k.strip() for k in ids) or len(set(ids)) != len(ids):
        raise ValueError("Expected distinct evidence labels")
    original = choose(events, target=target, question=question, fits=fits)
    if len(original) == len(events) or not target.strip():
        return original

    kept = {e["id"] for e in original}
    texts = [_normalize(e["text"]) for e in events]
    keys = [codes(text) for text in texts]
    root = codes(target)
    obj = _normalize(target).strip()
    # Protected rows and recency picks are not independent graph roots.
    anchors = {
        i
        for i, key in enumerate(keys)
        if ids[i] in kept and key == root and (root or _mentions(texts[i], obj))
    }
    if not anchors:
        return original
    names = [_names(text) for text in texts]
    bridges = _cross_links(texts, keys, anchors, names, root)
    seen = {(e["kind"], e["text"]) for e in original}
    ranked = None
    result = original
    for _ in range(3):
        # Grow only through records already admitted. A new object identifier
        # cannot join on vocabulary or a name alone.
        labels = set().union(*(names[i] for i in anchors)) - {obj}
        options = []
        for i, event in enumerate(events):
            if ids[i] in kept or (event["kind"], event["text"]) in seen:
                continue
            if keys[i] - root:
                if i in bridges:
                    options.append((2, 0, i))
                continue
            shared = keys[i] & root
            forward = {s for s in labels if _linked(texts[i], s)}
            reverse = {s for s in names[i] - {obj} if any(_linked(texts[j], s) for j in anchors)}
            links = forward | reverse
            if not shared and not links:
                continue
            options.append((len(links), len(shared), i))
        if not options:
            break
        # The old lexical pass is a tie-breaker, never an admission rule.
        if ranked is None:
            ranked = {
                e["id"]
                for e in supplement(
                    events, target=target, question=question, fits=fits, max_additions=3
                )
            }
        options.sort(key=lambda x: (*x[:2], ids[x[2]] in ranked, -x[2]), reverse=True)
        for option in options:
            i = option[2]
            trial = [e.copy() for e in events if e["id"] in kept or e["id"] == ids[i]]
            if fits(trial):
                result = trial
                kept.add(ids[i])
                if i not in bridges:
                    anchors.add(i)
                seen.add((events[i]["kind"], events[i]["text"]))
                break
        else:
            break
    return result
