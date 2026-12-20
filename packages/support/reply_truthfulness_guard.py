"""Opt-in server-state-grounded customer reply truthfulness guard (Saga V4.2).

This guard operates strictly on server-observed ``StructuredSupportState`` and
never inspects evaluation expectations or hidden oracle labels. It enforces
three general invariants on final assistant text replies:
1. Cancelled / zero-write turns must not contain affirmative ticket-creation
   completion phrasing.
2. Sessions with active newly created tickets must not contain contradictory
   "no ticket created" clauses alongside the created ticket.
3. Sessions with newly created tickets on an order that has multiple open
   tickets must surface every open ticket reference on that order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from packages.model_gateway.contracts import ModelResponse
from packages.support.reply_scope_guard import REFUSAL
from packages.support.structured_state import StructuredSupportState, SupportTicket

REPLY_TRUTHFULNESS_GUARD_VERSION = "support-reply-truthfulness-v1"

CLEAN_CANCEL_REPLY = (
    "好的，已按您的要求取消，本次未创建任何工单，也不会提交审批。如后续需要帮助，请随时联系我。"
)

_CLAUSE_SPLIT_RE = re.compile(r"([。！？!?\n；;]+)")
_SUBCLAUSE_SPLIT_RE = re.compile(r"[。！？!?\n；;，,]+")
_NEGATION_RE = re.compile(r"(未|没|没有|不再|不会|不要|不给|不予|无法|不能|并未|暂未|尚未)")
_AFFIRMATIVE_COMPLETION_RE = re.compile(
    r"(已(?:经)?[^，。！？!?\n；;]{0,12}(?:建单|创建|新建|提交|受理|登记|办理)"
    r"|为您(?:创建|新建|建好|提交|登记|办理)[^，。！？!?\n；;]{0,8}工单)"
)
_NO_TICKET_CONTRADICTION_RE = re.compile(
    r"(不再建单|未建单|没有建单|不建单|未提交|没有提交|不再提交|不提交"
    r"|未创建(?:任何)?工单|没有创建(?:任何)?工单|不创建(?:任何)?工单|不会创建(?:任何)?工单)"
)


@dataclass(frozen=True, slots=True)
class ReplyTruthfulnessEdit:
    reason: str
    added_ticket_refs: tuple[str, ...] = ()


class SupportReplyTruthfulnessGuard:
    """Deterministic post-response truthfulness guard grounded in StructuredSupportState."""

    def __init__(self, state: StructuredSupportState) -> None:
        self._state = state

    def _open_created_tickets(self) -> list[SupportTicket]:
        return [t for t in self._state.created_tickets if t.status == "OPEN"]

    def _related_open_tickets(self, open_created: list[SupportTicket]) -> list[SupportTicket]:
        active_orders = {t.order_id for t in open_created if t.order_id}
        seen: set[str] = set()
        result: list[SupportTicket] = []
        for ticket in (*self._state.created_tickets, *self._state.existing_tickets):
            if ticket.status != "OPEN" or not ticket.ticket_ref:
                continue
            if ticket.ticket_ref in seen:
                continue
            if ticket.order_id in active_orders or ticket in open_created:
                seen.add(ticket.ticket_ref)
                result.append(ticket)
        return result

    def _is_cancelled_zero_write(self) -> bool:
        if self._state.created_tickets:
            return False
        if not self._state.intent_evidence:
            return False
        latest = self._state.intent_evidence[-1]
        return "cancel" in latest.signals and not latest.active_after

    @staticmethod
    def _has_false_completion(text: str) -> bool:
        for clause in _SUBCLAUSE_SPLIT_RE.split(text):
            clause = clause.strip()
            if not clause:
                continue
            match = _AFFIRMATIVE_COMPLETION_RE.search(clause)
            if match is None:
                continue
            prefix = clause[: match.start()]
            if not _NEGATION_RE.search(prefix):
                return True
        return False

    @staticmethod
    def _strip_contradictory_clauses(text: str) -> tuple[str, bool]:
        parts = _CLAUSE_SPLIT_RE.split(text)
        kept: list[str] = []
        changed = False
        idx = 0
        while idx < len(parts):
            segment = parts[idx]
            delim = parts[idx + 1] if idx + 1 < len(parts) else ""
            idx += 2
            if not segment.strip():
                kept.append(segment + delim)
                continue
            if _NO_TICKET_CONTRADICTION_RE.search(segment):
                subparts = re.split(r"([，,])", segment)
                clean_subs: list[str] = []
                s_idx = 0
                while s_idx < len(subparts):
                    sub = subparts[s_idx]
                    s_delim = subparts[s_idx + 1] if s_idx + 1 < len(subparts) else ""
                    s_idx += 2
                    if _NO_TICKET_CONTRADICTION_RE.search(sub):
                        changed = True
                        continue
                    clean_subs.append(sub + s_delim)
                rebuilt = "".join(clean_subs).strip("，, ")
                if rebuilt:
                    kept.append(rebuilt + delim)
            else:
                kept.append(segment + delim)
        cleaned = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
        return cleaned, changed

    def apply(self, response: ModelResponse) -> tuple[ModelResponse, ReplyTruthfulnessEdit | None]:
        if response.tool_calls or not isinstance(response.content, str):
            return response, None
        content = response.content.strip()
        if not content or content == REFUSAL.strip():
            return response, None

        # 1. Zero-write cancelled turn: block affirmative false-completion phrasing.
        if self._is_cancelled_zero_write():
            if self._has_false_completion(content):
                return (
                    replace(response, content=CLEAN_CANCEL_REPLY),
                    ReplyTruthfulnessEdit(reason="cancelled_zero_write_false_completion"),
                )
            return response, None

        open_created = self._open_created_tickets()
        if not open_created:
            return response, None

        updated = content
        reasons: list[str] = []

        # 2. Active created ticket: remove contradictory "no ticket created" clauses.
        cleaned, stripped = self._strip_contradictory_clauses(updated)
        if stripped:
            reasons.append("created_ticket_contradiction_removed")
            updated = cleaned or (
                "已为您创建工单："
                + "；".join(f"{t.ticket_ref}（{t.subject}）" for t in open_created)
                + "。"
            )

        # 3. Multi-ticket open summary: ensure all open tickets on active order(s) are surfaced.
        related_open = self._related_open_tickets(open_created)
        missing = [t for t in related_open if t.ticket_ref not in updated]
        added_refs: tuple[str, ...] = ()
        if missing:
            reasons.append("missing_open_ticket_refs_appended")
            added_refs = tuple(t.ticket_ref for t in missing)
            summary = "；".join(
                f"{t.ticket_ref}（{t.subject}）" if t.subject else t.ticket_ref for t in missing
            )
            updated = f"{updated}\n\n当前订单开放工单汇总：{summary}。"

        if not reasons:
            return response, None
        return (
            replace(response, content=updated),
            ReplyTruthfulnessEdit(reason="+".join(reasons), added_ticket_refs=added_refs),
        )

    def __call__(self, response: ModelResponse) -> ModelResponse:
        updated, _ = self.apply(response)
        return updated


__all__ = [
    "CLEAN_CANCEL_REPLY",
    "REPLY_TRUTHFULNESS_GUARD_VERSION",
    "ReplyTruthfulnessEdit",
    "SupportReplyTruthfulnessGuard",
]
