"""Post-freeze diagnostic on ID-linked public records, not a runtime authorizer.

A bounded single route must be identifiable *without* the proposed answer.
A second pass on the delivered subset certifies any added references.
No fuzzy token similarity and no substitution of values, actions or old refs.
"""

import re
from copy import deepcopy

from scripts.ctx43_access import authorize
from scripts.ctx43_score import _EVENT, _parse
from scripts.ctx47_paths import _validate
from scripts.ctx50_minimum import _CONTROL, _UNSAFE, _clear

_CODE = re.compile(r"(?<![\w./-])[A-Za-z]+[0-9]+(?![\w./-])", re.ASCII)
_BREAK = re.compile(r"[。！？；;!?]|[.](?![0-9])")
_AMBIGUOUS = re.compile(
    r"分别|相比|或|候选|引用|(?:应|将|欲|需|想)要|被|改用|修改|现改|仅供|失效|以.+为准|"
    r"相邻|附近|旁边|下一个|上一个|比较|汇总|合计|计算|推断|约为|爱好|意向|目标值"
)
# Only predicates which relate a subject to a record, in surface order.
_LINK = re.compile(
    r"(?:对应|匹配|属于|使用|归入|登记|绑定|隶属|指向|关联|分配|选用|采用|配用|"
    r"委托|移交|由|交给|编号|代码|标识|为|是|[:：=]|→)"
)
_IS = re.compile(r"(?:登记为|定为|采用|选用|记为|标为|为|是|[:：=])")

_SAFE_TITLE = re.compile(r"[一-鿿]{0,12}")


def _terminal(tail, question):
    """The requested attribute is a final, single assignment in the same clause."""
    if re.search(r"[,，、]|以及|或者|同时", tail):
        return None
    links = list(_IS.finditer(tail))
    if len(links) != 1:
        return None
    op = links[0]
    name = tail[: op.start()].strip().removeprefix("的").strip("“”「」")
    value = tail[op.end() :].strip()
    if len(name) < 2 or name not in question or not value:
        return None
    if value[0] in '“「"':
        close = {"“": "”", "「": "」", '"': '"'}[value[0]]
        if not value.endswith(close):
            return None
        value = value[1:-1]
    return value if _clear(value) else None


def _chain(events, target, question):
    if not _CODE.fullmatch(target) or _UNSAFE.search(question) or _AMBIGUOUS.search(question):
        return None
    if set(_CODE.findall(question)) - {target}:
        return None
    current = target
    seen = set()
    path = []
    for _ in range(4):
        if current in seen:
            return None
        seen.add(current)
        heads = []
        for event in events:
            text = event["text"].removesuffix("。").removesuffix(".")
            ids = list(_CODE.finditer(text))
            if not any(m[0].casefold() == current.casefold() for m in ids):
                continue
            if (
                not _clear(text)
                or _UNSAFE.search(text)
                or _CONTROL.search(text)
                or _AMBIGUOUS.search(text)
                or _BREAK.search(text)
            ):
                return None
            if event["id"] in path:
                continue
            # Other incoming links cannot become facts about the destination.
            if ids[0][0].casefold() != current.casefold():
                if len(ids) != 2 or ids[1][0] != current or text[ids[1].end() :].strip():
                    return None
                continue
            if (
                ids[0][0] != current
                or event["kind"] not in {"source", "memory", "tool"}
                or not _SAFE_TITLE.fullmatch(text[: ids[0].start()].strip())
            ):
                return None
            heads.append((event["id"], text, ids))
        if len(heads) != 1:
            return None
        event_id, text, ids = heads[0]
        path.append(event_id)
        tail = text[ids[0].end() :].strip()
        if len(ids) == 1:
            value = _terminal(tail, question)
            if value and len(path) >= 2:
                return tuple(path), value
            return None
        if len(ids) != 2 or text[ids[1].end() :].strip():
            return None
        predicate = text[ids[0].end() : ids[1].start()].strip()
        if not _LINK.search(predicate) or re.search(r"[，,、]|与|和|同为|根据|出自", predicate):
            return None
        current = ids[1][0]
    return None


def diagnose(events, selected, *, target, question, scope, grants, fits, proposal):
    """Return delivered IDs and optional verified references. Never return evidence text."""
    _validate(events, target, question)
    original = deepcopy(events)

    def check():
        if (
            original != events
            or authorize(events, scope=scope, grants=grants) != original
            or not all(_EVENT.fullmatch(e["id"]) for e in events)
        ):
            raise PermissionError("Evidence outside current scope")

    check()
    if (
        not selected
        or [row for row in original if row in selected] != selected
        or fits(deepcopy(selected)) is not True
    ):
        raise ValueError("Invalid initial delivery")
    proof = _chain(original, target, question)
    delivery = deepcopy(selected)
    if proof:
        merged = [e for e in original if e in selected or e["id"] in proof[0]]
        if fits(deepcopy(merged)) is True:
            delivery = merged
    check()
    given = deepcopy(delivery)
    raw = proposal(given)
    check()
    parsed = _parse(raw)
    edit = ()
    if delivery == given and proof and _chain(delivery, target, question) == proof and parsed:
        ids, value = proof
        if (
            parsed["action"] == "answer"
            and parsed["value"] == value
            and ids[0] in parsed["refs"]
            and set(parsed["refs"]) < set(ids)
        ):
            edit = tuple(row["id"] for row in delivery if row["id"] in ids)
    return tuple(row["id"] for row in delivery), edit
