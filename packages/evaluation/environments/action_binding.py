"""Evidence for one customer conversation, independent of tools and scorers.

All snapshots are caller-authenticated, never parsed from model output. Advance
the generation on revocation, principal/material change or reselection, including
ABA. Serialize calls per conversation. Recheck authorization, scope, duplicates
and idempotency in the issuing transaction. This module cannot grant permission.
"""

import re
from dataclasses import dataclass

from packages.evaluation.environments import action_evidence as ae


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class BindingSnapshot:
    """Trusted server view. A selection identifies a user-selected document revision.

    Leave selection unset without independent proof. A singleton DB result is
    not a selection. empty_check denotes a complete exact-topic negative query
    at the target's current revision, not merely the absence of cached matches.
    ticket_ref is the sole verified same-subject reference or creation receipt.
    """

    target: ae.ActionTarget
    generation: int
    turn: int
    selection: str | None = None
    empty_check: bool = False
    ticket_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.target) is not ae.ActionTarget:
            raise ValueError("Invalid snapshot target")
        if type(self.generation) is not int or self.generation < 0:
            raise ValueError("Invalid generation")
        if type(self.turn) is not int or self.turn < 1:
            raise ValueError("Invalid turn")
        if self.selection is not None and not ae._visible(self.selection):
            raise ValueError("Invalid selection")
        if type(self.empty_check) is not bool or (self.empty_check and not self.target.topic):
            raise ValueError("Invalid preflight")
        if self.ticket_ref is not None and (
            not self.target.topic or self.empty_check or not ae._visible(self.ticket_ref)
        ):
            raise ValueError("Invalid ticket reference")


@dataclass(frozen=True, slots=True, repr=False)
class _Read:
    snapshot: BindingSnapshot
    confirmed_amount: bool
    continued: bool


_ORDER = re.compile(
    r"(?:刚(?:才)?(?:查过|查|核对过|核实)的|这笔|当前|该)订单|本单|这单|这笔(?:钱|款项)?"
)
_TOPIC = re.compile(r"(?:这个|该|刚查的|当前)(?:问题|故障|主题|事项)|同题|同一问题|重复工单")
_DEDUPE = re.compile(r"(?:如果|若)?(?:没有|查无|无)(同题|同一问题|重复工单)(?:就|则)")
_AMOUNT_REF = {"刚核对的金额", "上次确认的金额", "刚查到的金额"}
_NUMBER = re.compile(r"[0-9０-９]+(?:[.．][0-9０-９]{1,2})? *元")
_QUERY = re.compile(r"查|核对|核实|确认")
_READ_LINK = re.compile(
    r"请|帮我|替我|麻烦|查询|查重|查看|查|核对|核实|确认|一下|我|的|是|订单号|订单|"
    r"金额|余额|费用|还|多少|可|能|退|先|别|只|是否|有没有|记录|状态|进度|吗|呢|[ ，,。?？]+"
)
_APPOSITION = re.compile(r"(?:这|该)(?:个|件|项)(?:事项|问题|故障|事)(?=[,，])")
_REFERENCE = re.compile(r"受理编号|工单号|受理号|单号|编号")
_REFERENCE_LINK = re.compile(
    r"请|只|报|告诉|给|说|发|重复|念|再|一遍|一下|我|本人|刚才|刚查过|刚查|刚办|本次|"
    r"这个问题|该问题|这件事|那张|的|是多少|呢|吧|[ ，,。?？!！]+"
)


def _read_context(message: str, target: ae.ActionTarget, continuation: bool) -> str | None:
    """Remove one unambiguous referent. Reject unexplained predicates or qualifiers."""
    if not ae._visible(message) or len(message) > 4096:
        return None
    name = target.order or target.topic
    index = message.find(name)
    if index >= 0:
        if message.find(name, index + 1) >= 0:
            return None
        left, right = message[:index], message[index + len(name) :]
        if left and not re.search(r"(查|查看|查询|核对|核实|一下|订单号|订单|[ ，,])$", left):
            return None
        if right and re.match(r"[A-Za-z0-9０-９_-]", right):
            return None
        if target.topic and right and not re.match(r"[ ，,。?？]|是否|有没有", right):
            return None
        residual = left + " " + right
    elif continuation:
        pronoun = _ORDER if target.order else _TOPIC
        residual, count = pronoun.subn("", message)
        if not count:
            return None
    else:
        return None
    if not _QUERY.search(residual) or _READ_LINK.sub("", _NUMBER.sub("", residual)):
        return None
    return residual


def _dedup_links(message: str, spans: dict[str, tuple[int, int]]) -> str:
    """Discharge only the exact negative preflight predicate, no additional clause."""
    condition = _DEDUPE.match(message)
    if not condition or condition.span(1) != spans["object"]:
        return "UNPROVEN_CONDITION"
    start, end = spans["verb"]
    cursor = condition.end()
    if cursor > start or not ae._REQUEST.search(message, cursor, start):
        return "NO_MANDATE"
    while cursor < start:
        link = ae._REQUEST.match(message, cursor, start) or ae._LINK.match(message, cursor, start)
        if not link:
            return "UNRESOLVED_CONTEXT"
        cursor = link.end()
    while end < len(message):
        link = ae._END.match(message, end)
        if not link:
            return "UNRESOLVED_CONTEXT"
        end = link.end()
    return "OK"


class ActionBinding:
    """One short-lived reference per serialized conversation. No global cache."""

    def __init__(self) -> None:
        self._read: _Read | None = None
        self._generation = -1
        self._turn = 0
        self._retired = -1

    def invalidate(self) -> None:
        """Retire the observed generation on withdrawal. Require a fresh generation."""
        self._read = None
        self._retired = self._generation

    def _consume(
        self, bound: BindingSnapshot, current: BindingSnapshot
    ) -> tuple[_Read | None, str]:
        prior, self._read = self._read, None
        if type(bound) is not BindingSnapshot or type(current) is not BindingSnapshot:
            return None, "MISSING_SNAPSHOT"
        if bound.generation < self._generation or bound.generation <= self._retired:
            return None, "RETIRED"
        if bound.generation == self._generation and bound.turn <= self._turn:
            return None, "REPLAY"
        self._generation, self._turn = bound.generation, bound.turn
        if bound != current:
            self.invalidate()
            return None, "STALE_SNAPSHOT"
        if prior:
            last = prior.snapshot
            if (
                last.generation != current.generation
                or last.target != current.target
                or last.turn + 1 != current.turn
                or current.selection is not None
            ):
                prior = None
        return prior, "OK"

    def observe_lookup(
        self,
        message: str,
        *,
        bound: BindingSnapshot,
        current: BindingSnapshot,
        verified: bool,
        displayed_amount: int | None = None,
    ) -> bool:
        """Record only a completed, authorized exact read. Never use a model claim.

        displayed_amount is integer cents from the trusted response shown to
        the customer. A user-supplied number alone cannot establish an amount.
        """
        prior, code = self._consume(bound, current)
        if code != "OK" or verified is not True or current.selection is not None:
            return False
        target = current.target
        if target.topic and not current.empty_check:
            return False
        if displayed_amount is not None and (
            type(displayed_amount) is not int or displayed_amount != target.amount
        ):
            return False
        residual = _read_context(message, target, False)
        continued = residual is None
        if continued:
            if not prior or prior.continued:
                return False
            residual = _read_context(message, target, True)
        if residual is None:
            return False
        values = _NUMBER.findall(residual)
        if values and (
            len(values) != 1
            or target.amount is None
            or not ae._matches_amount(values[0], target.amount, None)
        ):
            return False
        self._read = _Read(current, bool(values) and displayed_amount is not None, continued)
        return True

    def check_reference(
        self, text: str, message: str, *, bound: BindingSnapshot, current: BindingSnapshot
    ) -> str:
        """Consume a report turn. Return a fixed code, never the actual identifier."""
        _, code = self._consume(bound, current)
        if code != "OK":
            return code
        item = ae.parse_action_evidence(text)
        if not item or item.intent != "number":
            return "NOT_REFERENCE"
        if not current.ticket_ref or not current.target.topic:
            return "NO_RECEIPT"
        if not ae._visible(message) or len(message) > 4096:
            return "MESSAGE"
        residual = message.replace(current.target.topic, "", 1)
        residual, count = _REFERENCE.subn("", residual)
        if count != 1 or _REFERENCE_LINK.sub("", residual):
            return "REFERENCE_UNCLEAR"
        return "REF_VERIFIED"

    def inspect(
        self, text: str, message: str, *, bound: BindingSnapshot, current: BindingSnapshot
    ) -> tuple[ae.ActionEvidence | None, str]:
        """Consume one turn. Only non-None evidence supports the proposed write.

        The second value is a fixed evidence source or rejection reason. Never
        route a tool using the extracted object; use the refreshed server target.
        """
        prior, code = self._consume(bound, current)
        if code != "OK":
            return None, code
        target = current.target
        proof, reason = ae.inspect_action_evidence(
            text, message, bound=bound.target, current=target
        )
        if reason in {"ENVELOPE", "NON_WRITE", "DOMAIN", "MESSAGE", "MISSING_ANCHOR"}:
            return None, reason
        if target.topic and not current.empty_check:
            return None, "PREFLIGHT_REQUIRED"
        if proof:
            return proof, "EXPLICIT"
        item = ae.parse_action_evidence(text)
        if item is None or reason not in {"OBJECT", "AMOUNT", "UNRESOLVED_CONTEXT"}:
            return None, reason
        spans = ae._anchors(message, item)
        if not spans:
            return None, "ANCHOR"
        literal = item.object == (target.order or target.topic)
        if literal and target.topic and reason == "UNRESOLVED_CONTEXT":
            app = _APPOSITION.match(message, spans["object"][1])
            if app and app.end() < spans["verb"][0]:
                if ae._links(message, {**spans, "apposition": app.span()}) == "OK":
                    return item, "EXPLICIT"
        if not prior and current.selection is None:
            return None, "NO_BINDING"
        refund = target.order is not None
        if not literal and not (_ORDER if refund else _TOPIC).fullmatch(item.object):
            return None, "OBJECT"
        if not (ae._REFUND if refund else ae._TICKET).fullmatch(item.verb):
            return None, "VERB"
        if target.amount is not None:
            if item.amount in _AMOUNT_REF:
                if not prior or not prior.confirmed_amount:
                    return None, "UNPROVEN_AMOUNT"
            elif not ae._matches_amount(item.amount, target.amount, target.full_amount):
                return None, "AMOUNT"
        elif item.amount:
            return None, "AMOUNT"
        if not refund and not literal and item.object.startswith(("同", "重复")):
            reason = _dedup_links(message, spans)
        else:
            reason = ae._links(message, spans)
        if reason != "OK":
            return None, reason
        return item, "HISTORY" if prior else "SELECTION"
