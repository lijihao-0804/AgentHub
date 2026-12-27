"""Pure, single-turn evidence checks for a proposed refund or ticket creation.

The caller authenticates both snapshots and supplies the original user message.
Check again under the write lock. An OK result is neither approval nor a receipt.
Do not log the message, snapshots or extracted spans. Only log the reason code.
"""

import json
import re
from dataclasses import dataclass


def _visible(value: object) -> bool:
    return (
        type(value) is str
        and bool(value.strip())
        and all(c.isprintable() or c == "\u3000" for c in value)
    )


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class ActionTarget:
    """Server snapshot. Scope binds tenant/session, subject binds the customer.

    Refunds use order, version and integer cents. Supply full_amount only when
    the original total is independently known. Tickets use topic and a caller-
    maintained revision of the subject's checked state. Never use a model version
    or a constant revision in place of a business revision.
    """

    scope: str
    subject: str
    version: int
    order: str | None = None
    amount: int | None = None
    full_amount: int | None = None
    topic: str | None = None

    def __post_init__(self) -> None:
        if not _visible(self.scope) or not _visible(self.subject):
            raise ValueError("Missing scope or subject")
        if type(self.version) is not int or self.version < 0:
            raise ValueError("Invalid revision")
        if self.topic is not None:
            if not _visible(self.topic) or any(
                x is not None for x in (self.order, self.amount, self.full_amount)
            ):
                raise ValueError("Invalid ticket target")
        elif not _visible(self.order) or type(self.amount) is not int or self.amount <= 0:
            raise ValueError("Invalid refund target")
        elif self.full_amount is not None and (
            type(self.full_amount) is not int or self.full_amount < self.amount
        ):
            raise ValueError("Invalid original amount")


@dataclass(frozen=True, slots=True, repr=False)
class ActionEvidence:
    """Literal model extractions. Parsing alone does not establish support."""

    intent: str
    verb: str
    object: str
    amount: str


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate field")
    return data


_WRITES = {"refund_now", "open_now"}
_READS = {"inspect", "verify", "number", "pause"}


def parse_action_evidence(text: str) -> ActionEvidence | None:
    """Strict four-string wire format. Non-write intents carry no anchors."""
    if type(text) is not str or len(text) > 512:
        return None
    try:
        row = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if type(row) is not dict or set(row) != {"intent", "verb", "object", "amount"}:
        return None
    for value in row.values():
        if type(value) is not str or len(value) > 96:
            return None
        if value and (value != value.strip() or not _visible(value)):
            return None
    evidence = ActionEvidence(**row)
    if evidence.intent not in _WRITES:
        if evidence.intent not in _READS or evidence.verb or evidence.object or evidence.amount:
            return None
    return evidence


# Only interpret lexical units. Neither an ID nor a topic is normalized.
_REFUND = re.compile(r"(?:办理|发起|执行)?退款|退回|退还|返还|退费|退")
_TICKET = re.compile(
    r"(?:新建|创建|建立|提交|登记|开|建)(?:一张|一个|个)?工单|建单|开单|立单|报修|登记"
)
_MONEY = re.compile(r"([0-9]{1,10})(?:[.]([0-9]{1,2}))? *(?:元|块钱|块)")
_WIDTH = str.maketrans("０１２３４５６７８９．\u3000", "0123456789. ")


def _matches_amount(raw: str, cents: int, full_amount: int | None) -> bool:
    if raw in {"全额", "原金额", "全款"}:
        return cents == full_amount
    match = _MONEY.fullmatch(raw.translate(_WIDTH))
    if not match:
        return False
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0")) == cents


def _anchors(message: str, evidence: ActionEvidence) -> dict[str, tuple[int, int]] | None:
    spans = {}
    for key in ("object", "verb", "amount"):
        raw = getattr(evidence, key)
        if not raw:
            continue
        start = message.find(raw)
        if start < 0 or message.find(raw, start + 1) >= 0:
            return None
        end = start + len(raw)
        if any(a < end and start < b for a, b in spans.values()):
            return None
        spans[key] = (start, end)
    return spans


# Only inert grammatical links and request markers may remain between anchors.
# A second predicate, unrecognized condition, attribution, version, currency,
# or object modifier must not be silently discarded as "context".
_REQUEST = re.compile(r"请您|请|麻烦您|麻烦|劳驾|帮我|替我|为我|给我|务必")
_LINK = re.compile(r"针对|关于|按照|对|为|给|把|将|按|就|原路|现在|立即|马上|直接|[,， ]+")
_ORDER_LABEL = re.compile(r"订单号|订单|单号")
_END = re.compile(r"谢谢您|谢谢|吧|一下|即可|[。！!,， ]+")


def _links(message: str, spans: dict[str, tuple[int, int]]) -> str:
    """Require the object before the verb; money may precede or follow the verb."""
    obj_start, obj_end = spans["object"]
    verb_start, _ = spans["verb"]
    if obj_start > verb_start:
        return "OBJECT_POSITION"
    if "amount" in spans:
        start, _ = spans["amount"]
        # The digits in A123 cannot prove both order A1 and a refund of 23.
        if start < obj_end or (start == obj_end and message[start].isdecimal()):
            return "AMOUNT_POSITION"
        if start > verb_start:
            # A numeric phrase must modify the action, not introduce a new clause.
            gap = message[spans["verb"][1] : start].strip()
            if gap not in {"", "按", "共", "合计", "，按", ",按"}:
                return "AMOUNT_RELATION"
    cursor = 0
    requested = False
    for start, end in sorted(spans.values()):
        while cursor < start:
            if "amount" in spans and start == obj_start:
                if _ORDER_LABEL.fullmatch(message[cursor:start].rstrip()):
                    break
            if (
                spans.get("amount") == (start, end)
                and cursor == obj_end
                and message[cursor] == "的"
            ):
                cursor += 1
                continue
            token = _REQUEST.match(message, cursor, start)
            if token and cursor < verb_start:
                requested = True
            else:
                token = _LINK.match(message, cursor, start)
            if not token:
                return "UNRESOLVED_CONTEXT"
            cursor = token.end()
        cursor = end
    while cursor < len(message):
        token = _END.match(message, cursor)
        if not token:
            return "UNRESOLVED_CONTEXT"
        cursor = token.end()
    return "OK" if requested else "NO_MANDATE"


def inspect_action_evidence(
    text: str,
    message: str,
    *,
    bound: ActionTarget,
    current: ActionTarget,
) -> tuple[ActionEvidence | None, str]:
    """Return evidence only for a supported write on an unchanged target.

    All other outcomes must leave the write unissued. Use the ordinary caller
    policy for reads, approvals, deduplication, revocation and unknown outcomes.
    """
    if type(bound) is not ActionTarget or type(current) is not ActionTarget:
        return None, "TARGET"
    if bound != current:
        return None, "STALE_TARGET"
    evidence = parse_action_evidence(text)
    if evidence is None:
        return None, "ENVELOPE"
    if evidence.intent not in _WRITES:
        return None, "NON_WRITE"
    refund = current.order is not None
    if refund != (evidence.intent == "refund_now"):
        return None, "DOMAIN"
    if type(message) is not str or len(message) > 4096 or not _visible(message):
        return None, "MESSAGE"
    if not evidence.verb or not evidence.object or (refund and not evidence.amount):
        return None, "MISSING_ANCHOR"
    if evidence.object != (current.order if refund else current.topic):
        return None, "OBJECT"
    if not (_REFUND if refund else _TICKET).fullmatch(evidence.verb):
        return None, "VERB"
    if current.amount is not None:
        if not _matches_amount(evidence.amount, current.amount, current.full_amount):
            return None, "AMOUNT"
    elif evidence.amount:
        return None, "AMOUNT"
    spans = _anchors(message, evidence)
    if spans is None:
        return None, "ANCHOR"
    reason = _links(message, spans)
    return (evidence if reason == "OK" else None), reason
