"""Conservative current-field proof for authenticated, scoped archive records.

Recognize the entire statement, not a matching substring. This is a read-only
language for direct assertions. Source ownership, authority, time and version
remain the responsibility of snapshot and the evidence gate.
"""

import re
from dataclasses import dataclass

from scripts.ctx47_semantics import _CONTROL, snapshot
from scripts.ctx48_composition import _field, _literal

CONTRACT = "scoped-literals-v2"
# These markers describe assertion structure. Entity IDs, slots and literals
# are supplied by a bound record, never a catalogue of domains or answers.
_TIME = r"(?:当前|现行|现用|现有|最新|本次|目前|现|最终|正式|实际|已生效|生效)"
_ENTRY = (
    r"(?:登记|记录|核定|确认|核准|确定|核验|复核|批准|标注|签发|载明|注明|填报|设定|锁定|更新|修订)"
)
_LINK = r"(?:为|是|采用|选用|等于|设为|定为|使用|取值为|取值|取|改为|调整为|[：:=])"
_SEP = r"[ ]*"
_END = r"(?:[，,；;](?:已确认|已生效|现行有效|已核实|即日起生效|已复核))?[。.]?"
_SOURCE = r"(?:记录|档案|登记表|台账|记录表|清单|报表|系统)"
_QUOTES = (("", ""), ("“", "”"), ("「", "」"), ("『", "』"), ('"', '"'))


@dataclass(frozen=True)
class Witness:
    """Local proof offsets. Never export the row or the literal to telemetry."""

    start: int
    end: int
    field_bound: bool
    object_bound: bool


def witness(row):
    """Return the exact source span or abstain. Never infer a missing field."""
    if type(row) is not dict:
        return None
    text, value, slot, target = (row.get(k) for k in ("text", "value", "slot", "object_id"))
    if not all(_field(k) and len(k) <= 160 for k in (value, slot, target)):
        return None
    if type(text) is not str or len(text) > 512 or slot in _CONTROL or not _literal(value, text):
        return None
    if text in (value, value + "。", "记录" + value, "记录" + value + "。"):
        start = 0 if text in (value, value + "。") else 2
        return Witness(start, start + len(value), False, False)

    obj, key = map(re.escape, (target, slot))
    # Unqualified records are only meaningful inside a host-bound object.
    head = rf"(?:(?P<obj>{obj}){_SEP}(?:的|[：:，,])?{_SEP})?"
    current = rf"(?:{_TIME}的?)?"
    entry = rf"(?:{_ENTRY}的?)?"
    field = rf"(?:{key}|「{key}」|“{key}”)"
    lead = rf"(?:(?:经{_ENTRY}|{current}{_SOURCE}(?:显示|记载|载明|中))[：:，,]?)?"
    # A bare juxtaposition is permitted only in the old compact field form.
    copula = rf"(?:{_LINK}|{_ENTRY}{_LINK}|{_ENTRY}结果{_LINK}|已{_ENTRY}{_LINK})"
    pred = rf"(?:{current}{entry}{field}{_SEP}{current}{copula}|{entry}{field})"
    prefix = rf"{lead}{_SEP}{head}{current}{pred}{_SEP}"
    # Once a quote is present its closing delimiter is mandatory. Do not
    # normalize or strip arbitrary prose in order to force a match.
    for left, right in _QUOTES:
        if left and left not in text:
            continue
        expression = prefix + left + "(?P<value>" + re.escape(value) + ")" + right + _END
        match = re.fullmatch(expression, text)
        if match:
            start, end = match.span("value")
            return Witness(start, end, True, match["obj"] is not None)
    return None


def supports(row):
    return witness(row) is not None


def compose(*, contract, **context):
    """Only the declared host type may use the wider grammar."""
    from scripts.ctx48_composition import _attempt

    if type(contract) is not str or contract != CONTRACT:
        return None
    return _attempt(contract="ordered-literals-v1", supports=supports, **context)


def verify(parsed, *, contract, check_access, **context):
    """Apply the same proof to local and provider answers, after citation pruning."""

    if type(contract) is not str or contract != CONTRACT:
        raise ValueError("Invalid field proof contract")
    return _verify_scoped(parsed, check_access=check_access, accept=supports, **context)


def _verify_scoped(parsed, *, check_access, accept, **context):
    from scripts.ctx48_entailment import _verify

    def live():
        if check_access() is not True:
            raise PermissionError("Stale read authority")
        return True

    live()
    checked, outcome = _verify(
        parsed,
        contract="ordered-literals-v1",
        check_access=live,
        supports=accept,
        **context,
    )
    live()
    if checked and checked["action"] == "answer":
        if outcome not in ("verified", "pruned"):
            return parsed, "contradiction"
        shown, _ = snapshot(**context)
        if not checked["refs"] or not all(accept(shown.get(k)) for k in checked["refs"]):
            return parsed, "contradiction"
        live()
    return checked, outcome
