"""Compose ordered literal reads only under a host-declared field contract."""

import re
import unicodedata
from collections import Counter

from packages.agent_runtime.context.evidence_gate import decide
from scripts.ctx43_score import _EVENT, _HIDDEN
from scripts.ctx47_semantics import _CONTROL, snapshot


def _clear(text):
    return (
        type(text) is str
        and bool(text)
        and text == text.strip()
        and text.isprintable()
        and not _HIDDEN.search(text)
    )


def _field(text):
    # Normalize for rejection only. Never change the returned literals.
    return _clear(text) and "、" not in unicodedata.normalize("NFKC", text)


def _literal(value, text):
    if not _field(value) or not _clear(text) or value not in text:
        return False
    # An identifier fragment or the integer portion of a decimal is not
    # independently printed. Keep Chinese prose adjacent to codes valid.
    left = r"(?<![A-Za-z0-9_])" if value[0].isascii() and value[0].isalnum() else ""
    right = r"(?![A-Za-z0-9_])" if value[-1].isascii() and value[-1].isalnum() else ""
    if value[0].isdecimal():
        left += r"(?<!\d\.)(?<![+−-])"
    if value[-1].isdecimal():
        right += r"(?!\.\d)"
    return re.search(left + re.escape(value) + right, text) is not None


def supports_record(row):
    """Accept a whole, single-field rendering from a trusted structured source.

    The host owns the field, object and literal. Free prose, paraphrases,
    corrections and unit conversions need a different proof. No extraction
    based on merely finding the given value somewhere in a paragraph.
    """
    text, value, slot, target = (row.get(k) for k in ("text", "value", "slot", "object_id"))
    if not all(_clear(s) for s in (text, value, slot, target)):
        return False
    # A terminal stop is optional. In particular, never strip a decimal or
    # normalize full-width punctuation into a match.
    if text in {value, value + "。", "记录" + value, "记录" + value + "。"}:
        return True
    lead = r"(?:" + re.escape(target) + r"(?:的|[：:] ?| )?)?"
    field = r"(?:(?:登记|记录|核定)的?)?" + re.escape(slot)
    copula = r" *(?:为|是|选用|采用|等于|设为|[：:=])? *"
    return re.fullmatch(lead + field + copula + re.escape(value) + "。?", text) is not None


def _compose(*, scope, target, turn, records, visible, revoked, routes, supports=supports_record):
    path = routes[0]
    if not all(_field(slot) and slot not in _CONTROL for slot in path):
        return None
    shown, state = snapshot(
        scope=scope,
        target=target,
        turn=turn,
        records=records,
        visible=visible,
        revoked=revoked,
        routes=routes,
    )
    # Projection can collapse equal-valued twins. Count all current records
    # in this scope before looking up the delivered witnesses.
    active = set(state["active"])
    owned = [
        {k: v for k, v in row.items() if k != "text"}
        for row in records
        if row["workspace"] == scope.workspace
        and row["actor"] == scope.actor
        and row["object_id"] == target
    ]
    counts = Counter(row["slot"] for row in owned if row["id"] in active)
    fields = {row["slot"]: row for key, row in shown.items() if key in active}
    if any(counts[slot] != 1 or slot not in fields for slot in path):
        return None
    refs, values = [], []
    for slot in path:
        row = fields[slot]
        value, text = row["value"], row["text"]
        if not _literal(value, text) or not supports(row):
            return None
        if not _EVENT.fullmatch(row["id"]):
            return None
        refs.append(row["id"])
        values.append(value)
    gate = decide(
        owned,
        workspace=scope.workspace,
        actor=scope.actor,
        object_id=target,
        as_of=turn,
        routes=routes,
        visible=visible,
        cited=refs,
    )
    if not gate["accepted"]:
        return None
    return {"action": "answer", "value": "、".join(values), "refs": refs}


def compose(*, scope, target, turn, records, visible, revoked, routes, contract, check_access):
    """Return a read proposal or defer. No write, inference or alternate route."""
    return _attempt(
        scope=scope,
        target=target,
        turn=turn,
        records=records,
        visible=visible,
        revoked=revoked,
        routes=routes,
        contract=contract,
        check_access=check_access,
        supports=supports_record,
    )


def _attempt(
    *, scope, target, turn, records, visible, revoked, routes, contract, check_access, supports
):
    if (
        type(contract) is not str
        or contract != "ordered-literals-v1"
        or type(turn) is not int
        or not 1 <= turn <= 6
        or type(routes) is not list
        or len(routes) != 1
        or type(routes[0]) is not list
        or not 2 <= len(routes[0]) <= 4
        or not callable(check_access)
    ):
        return None
    try:
        if check_access() is not True:
            return None
        proposal = _compose(
            scope=scope,
            target=target,
            turn=turn,
            records=records,
            visible=visible,
            revoked=revoked,
            routes=routes,
            supports=supports,
        )
        return proposal if check_access() is True else None
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError):
        return None
