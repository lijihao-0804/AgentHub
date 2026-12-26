"""Server-observed structured support state for opt-in interactive runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

STATE_SCHEMA_VERSION = "support-structured-state-v1"
MODEL_STATE_MARKER = "[SERVER_OBSERVED_SUPPORT_STATE]"
MODEL_STATE_CLOSING_MARKER = "[/SERVER_OBSERVED_SUPPORT_STATE]"
_TRACKED_RESULT_TOOLS = frozenset({"query_customer", "query_tickets"})
_REUSABLE_TICKET_STATUSES = frozenset({"OPEN", "PENDING", "IN_PROGRESS"})

_CANCEL_RE = re.compile(
    r"(?:算了|先不要(?:了|办|建)?|不要(?:了|办|建|弄)|不用(?:了|再|办|建|弄|处理)|"
    r"不办了|不弄了|先不(?:办|弄|建|要|处理)|取消(?:吧|掉|了)?|撤销|"
    r"别(?:办|弄|建|处理)|不需要(?:了|再)?|停止(?:办理|处理)?|去掉|删掉|"
    r"不要(?=$|[，,。；;！!？?\s]|订单|这个|那个|其他|别的|[A-Za-z0-9]))"
)
_REPLACE_RE = re.compile(
    r"(?:改成|改为|换成|换为|换到|改到|转到|转成|改回|换回|重新(?:选|用|报|登记))"
)
_CORRECTION_RE = re.compile(r"(?:不对|错了|说错|弄错|打错|搞错|记错|并非|不是)")
_CONFIRMATION_POLICY_CORRECTION_RE = re.compile(
    r"(?:不对|错了|说错|弄错|打错|搞错|记错|并非|(?<!是)不是)"
)
_CONFIRM_RE = re.compile(
    r"(?:还是(?:办|办理|建|报|按|用|选|要|确认|登记)|重新(?:来|办|报|登记)|"
    r"再(?:给|帮|办|建|登记)|就按|按最开始|按一开始|按原来|办吧|办理吧|"
    r"确认(?:办理|建单)?|恢复办理|继续(?:办|办理)?|照刚才|照旧|按刚才)"
)
_ADDITIONAL_CONFIRM_RE = re.compile(r"(?:建|建单|登记|处理)吧|就这样|按这个(?:办|建|处理)?|就这个")
_ONLY_RE = re.compile(
    r"(?:只要|只建|只办|只处理|只保留|只登记|只给|只针对|只留|只做|"
    r"仅要|仅建|仅办|仅处理|仅保留|仅登记|仅给|仅针对|仅做)"
)
_ADDITIVE_RE = re.compile(r"(?:也一起|也要|还要|还有|另外|顺便|一起|同时|追加|再加|都要)")
_DEICTIC_RE = re.compile(r"(?:刚才那个|刚才的|上一个|那个|这个|它|原先那个|前面的|上面的)")
_STATUS_QUESTION_RE = re.compile(
    r"(?:了吗|了没有|是否|有没有|查查|看看|进度|什么情况|如何了|结果呢)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;！!\n]+")
_QUESTION_END_RE = re.compile(r"(?:吗|么|呢)\s*(?:[。.!！?？]\s*)?$|[?？]\s*$")


class SupportStateIdentityError(ValueError):
    """Raised when a state would bind to a different verified customer."""


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _is_success_status(value: Any) -> bool:
    raw = getattr(value, "value", value)
    return isinstance(raw, str) and raw.strip().lower() in {"success", "succeeded"}


def _normalize_issue_key(value: Any) -> str | None:
    text = _optional_text(value)
    if text is None:
        return None
    normalized = unicodedata.normalize("NFKC", text).casefold()
    key = re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE)
    return key or None


@dataclass(frozen=True, slots=True)
class VerifiedCustomer:
    customer_id: str
    customer_ref: str
    name: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> VerifiedCustomer:
        customer_id = _optional_text(value.get("customer_id"))
        customer_ref = _optional_text(value.get("customer_ref"))
        if customer_id is None or customer_ref is None:
            raise ValueError("verified customer requires customer_id and customer_ref")
        return cls(
            customer_id=customer_id,
            customer_ref=customer_ref,
            name=_optional_text(value.get("name")),
        )

    def matches(self, row: Mapping[str, Any]) -> bool:
        # Scoped tools may omit redundant identifiers. Check supplied values
        # before normalizing tickets, which do not retain owner fields.
        return all(
            row.get(key) is None or str(row[key]) == expected
            for key, expected in (
                ("customer_id", self.customer_id),
                ("customer_ref", self.customer_ref),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "customer_ref": self.customer_ref,
            "name": self.name,
        }

    def model_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "customer_ref": self.customer_ref,
            **({"name": self.name} if self.name is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class SupportOrder:
    order_id: str
    customer_id: str
    product: str | None = None
    ordered_at: str | None = None
    status: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> SupportOrder:
        order_id = _optional_text(value.get("order_id"))
        customer_id = _optional_text(value.get("customer_id"))
        if order_id is None or customer_id is None:
            raise ValueError("order requires order_id and customer_id")
        return cls(
            order_id=order_id,
            customer_id=customer_id,
            product=_optional_text(value.get("product")),
            ordered_at=_optional_text(value.get("ordered_at")),
            status=_optional_text(value.get("status")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "customer_id": self.customer_id,
            "product": self.product,
            "ordered_at": self.ordered_at,
            "status": self.status,
        }

    def model_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            **({"product": self.product} if self.product is not None else {}),
            **({"ordered_at": self.ordered_at} if self.ordered_at is not None else {}),
            **({"status": self.status} if self.status is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class SupportTicket:
    ticket_id: str | None
    ticket_ref: str | None
    order_id: str | None
    subject: str | None
    status: str | None

    @property
    def key(self) -> str:
        value = self.ticket_id or self.ticket_ref
        if value is None:
            raise ValueError("ticket requires ticket_id or ticket_ref")
        return value

    def same_ticket(self, other: SupportTicket) -> bool:
        return self.key == other.key or (
            self.ticket_ref is not None and self.ticket_ref == other.ticket_ref
        )

    @property
    def terminal(self) -> bool:
        return (self.status or "").strip().upper() in {"CLOSED", "CANCELLED"}

    @property
    def issue_key(self) -> str | None:
        return _normalize_issue_key(self.subject)

    @property
    def is_reusable(self) -> bool:
        return (self.status or "").strip().upper() in _REUSABLE_TICKET_STATUSES

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> SupportTicket | None:
        ticket_id = _optional_text(value.get("ticket_id"))
        ticket_ref = _optional_text(value.get("ticket_ref"))
        if ticket_id is None and ticket_ref is None:
            return None
        return cls(
            ticket_id=ticket_id,
            ticket_ref=ticket_ref,
            order_id=_optional_text(value.get("order_id")),
            subject=_optional_text(value.get("subject")),
            status=_optional_text(value.get("status")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "ticket_ref": self.ticket_ref,
            "order_id": self.order_id,
            "subject": self.subject,
            "status": self.status,
        }

    def model_dict(self) -> dict[str, Any]:
        label = self.ticket_ref or self.ticket_id
        return {
            **({"ticket_ref": label} if label is not None else {}),
            **({"order_id": self.order_id} if self.order_id is not None else {}),
            **({"subject": self.subject} if self.subject is not None else {}),
            **({"issue_summary": self.subject} if self.subject is not None else {}),
            **({"status": self.status} if self.status is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class IntentEvidence:
    run_id: str
    text_sha256: str
    signals: tuple[str, ...]
    mentioned_order_ids: tuple[str, ...]
    active_before: tuple[str, ...]
    active_after: tuple[str, ...]
    cancelled_by_turn: tuple[str, ...]
    superseded_by_turn: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "text_sha256": self.text_sha256,
            "signals": list(self.signals),
            "mentioned_order_ids": list(self.mentioned_order_ids),
            "active_before": list(self.active_before),
            "active_after": list(self.active_after),
            "cancelled_by_turn": list(self.cancelled_by_turn),
            "superseded_by_turn": list(self.superseded_by_turn),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> IntentEvidence:
        return cls(
            run_id=str(value["run_id"]),
            text_sha256=str(value["text_sha256"]),
            signals=tuple(str(item) for item in value.get("signals", ())),
            mentioned_order_ids=tuple(str(item) for item in value.get("mentioned_order_ids", ())),
            active_before=tuple(str(item) for item in value.get("active_before", ())),
            active_after=tuple(str(item) for item in value.get("active_after", ())),
            cancelled_by_turn=tuple(str(item) for item in value.get("cancelled_by_turn", ())),
            superseded_by_turn=tuple(str(item) for item in value.get("superseded_by_turn", ())),
        )


@dataclass(frozen=True, slots=True)
class GuardDecisionEvidence:
    run_id: str | None
    approval_id: str | None
    tool_identity: str
    order_id: str | None
    allowed: bool
    failure_code: str | None
    cause: str | None
    intent_status: str | None
    state_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "approval_id": self.approval_id,
            "tool_identity": self.tool_identity,
            "order_id": self.order_id,
            "allowed": self.allowed,
            "failure_code": self.failure_code,
            "cause": self.cause,
            "intent_status": self.intent_status,
            "state_version": self.state_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> GuardDecisionEvidence:
        return cls(
            run_id=_optional_text(value.get("run_id")),
            approval_id=_optional_text(value.get("approval_id")),
            tool_identity=str(value.get("tool_identity") or ""),
            order_id=_optional_text(value.get("order_id")),
            allowed=value.get("allowed") is True,
            failure_code=_optional_text(value.get("failure_code")),
            cause=_optional_text(value.get("cause")),
            intent_status=_optional_text(value.get("intent_status")),
            state_version=int(value.get("state_version", 0)),
        )


@dataclass(frozen=True, slots=True)
class WritePolicyDecisionEvidence:
    run_id: str | None
    tool_identity: str
    order_id: str | None
    allowed: bool
    failure_code: str | None
    cause: str | None
    intent_status: str | None
    existing_ticket_ref: str | None
    policy_version: str
    state_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "tool_identity": self.tool_identity,
            "order_id": self.order_id,
            "allowed": self.allowed,
            "failure_code": self.failure_code,
            "cause": self.cause,
            "intent_status": self.intent_status,
            "existing_ticket_ref": self.existing_ticket_ref,
            "policy_version": self.policy_version,
            "state_version": self.state_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> WritePolicyDecisionEvidence:
        return cls(
            run_id=_optional_text(value.get("run_id")),
            tool_identity=str(value.get("tool_identity") or ""),
            order_id=_optional_text(value.get("order_id")),
            allowed=value.get("allowed") is True,
            failure_code=_optional_text(value.get("failure_code")),
            cause=_optional_text(value.get("cause")),
            intent_status=_optional_text(value.get("intent_status")),
            existing_ticket_ref=_optional_text(value.get("existing_ticket_ref")),
            policy_version=str(value.get("policy_version") or ""),
            state_version=int(value.get("state_version", 0)),
        )


@dataclass(frozen=True, slots=True)
class TicketIssueDecision:
    decision: str
    reason: str
    order_id: str | None = None
    issue_key: str | None = None
    ticket_ref: str | None = None
    ticket_status: str | None = None


@dataclass(frozen=True, slots=True)
class SupportStatePrompt:
    content: str
    surfaced_counts: dict[str, int]
    state_version: int


@dataclass(frozen=True, slots=True)
class _Mention:
    position: int
    order_id: str


@dataclass(frozen=True, slots=True)
class _IntentTransition:
    active_order_ids: tuple[str, ...]
    cancelled_order_ids: tuple[str, ...]
    superseded_order_ids: tuple[str, ...]
    cancelled_by_turn: tuple[str, ...]
    superseded_by_turn: tuple[str, ...]
    signals: tuple[str, ...]
    mentioned_order_ids: tuple[str, ...]


def _ordered_unique(values: Sequence[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def _stable_set(existing: Sequence[str], current: set[str]) -> tuple[str, ...]:
    ordered = [item for item in existing if item in current]
    ordered.extend(sorted(current - set(existing)))
    return tuple(order for order in ordered if order in current)


def _month_day(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    iso = re.match(r"^\d{4}[-/](\d{1,2})[-/](\d{1,2})", value)
    if iso:
        return int(iso.group(1)), int(iso.group(2))
    short = re.match(r"^(\d{1,2})[-/月](\d{1,2})(?:日|号)?$", value)
    if short:
        return int(short.group(1)), int(short.group(2))
    return None


def _extract_order_mentions(text: str, orders: Sequence[SupportOrder]) -> tuple[_Mention, ...]:
    by_upper = {order.order_id.upper(): order.order_id for order in orders}
    found: list[_Mention] = []
    for upper_id, order_id in by_upper.items():
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_-]){re.escape(upper_id)}(?![A-Za-z0-9_-])",
            re.IGNORECASE,
        )
        found.extend(_Mention(match.start(), order_id) for match in pattern.finditer(text))

    for match in re.finditer(r"(?:尾号|后四位|末四位|尾数)\s*[:：]?\s*([A-Za-z0-9]{4,8})", text):
        suffix = match.group(1).upper()
        matches = [
            order.order_id
            for order in orders
            if re.sub(r"[^A-Za-z0-9]", "", order.order_id).upper().endswith(suffix)
        ]
        if len(matches) == 1:
            found.append(_Mention(match.start(), matches[0]))

    date_patterns = (
        r"(?:(?:\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*(?:日|号)",
        r"(?<!\d)\d{4}-(\d{1,2})-(\d{1,2})(?!\d)",
    )
    for pattern in date_patterns:
        for match in re.finditer(pattern, text):
            month, day = int(match.group(1)), int(match.group(2))
            matches = [
                order.order_id for order in orders if _month_day(order.ordered_at) == (month, day)
            ]
            if len(matches) == 1:
                found.append(_Mention(match.start(), matches[0]))

    found.sort(key=lambda item: item.position)
    ordered: list[_Mention] = []
    seen: set[str] = set()
    for item in found:
        if item.order_id not in seen:
            seen.add(item.order_id)
            ordered.append(item)
    return tuple(ordered)


def _clauses(text: str) -> tuple[tuple[int, int, str], ...]:
    result: list[tuple[int, int, str]] = []
    start = 0
    for match in _CLAUSE_SPLIT_RE.finditer(text):
        part = text[start : match.start()].strip()
        if part:
            result.append((start, match.start(), part))
        start = match.end()
    tail = text[start:].strip()
    if tail:
        result.append((start, len(text), tail))
    return tuple(result)


def _negated_mentions(text: str, orders: Sequence[SupportOrder]) -> tuple[str, ...]:
    excluded: list[str] = []
    for _start, _end, clause in _clauses(text):
        marker = re.search(
            r"(?:不是|并非|不要|换掉|去掉|取消)\s*(?:订单|单号|这个|那个|刚才那个)?",
            clause,
        )
        if marker is None:
            continue
        remainder = clause[marker.end() :]
        stop = re.search(r"(?:而是|是|改成|换成|改为|换为)", remainder)
        target_text = remainder[: stop.start()] if stop is not None else remainder
        excluded.extend(
            mention.order_id for mention in _extract_order_mentions(target_text, orders)
        )
    return _ordered_unique(excluded)


def _update_intents(
    text: str,
    orders: Sequence[SupportOrder],
    *,
    active_order_ids: Sequence[str],
    cancelled_order_ids: Sequence[str],
    superseded_order_ids: Sequence[str],
    write_confirmation: bool = False,
) -> _IntentTransition:
    status_question = bool(_QUESTION_END_RE.search(text.strip())) and bool(
        _STATUS_QUESTION_RE.search(text)
    )
    active = list(active_order_ids)
    cancelled = set(cancelled_order_ids)
    superseded = set(superseded_order_ids)
    previously_active = tuple(active)

    mentions_ordered = _extract_order_mentions(text, orders)
    mentions = _ordered_unique([item.order_id for item in mentions_ordered])
    mentioned_set = set(mentions)

    cancel_present = (not status_question) and bool(_CANCEL_RE.search(text))
    replace_present = (not status_question) and bool(_REPLACE_RE.search(text))
    correction_pattern = (
        _CONFIRMATION_POLICY_CORRECTION_RE if write_confirmation else _CORRECTION_RE
    )
    correction_present = (not status_question) and bool(correction_pattern.search(text))
    confirm_present = (not status_question) and bool(
        _CONFIRM_RE.search(text) or (write_confirmation and _ADDITIONAL_CONFIRM_RE.search(text))
    )
    additive_present = bool(_ADDITIVE_RE.search(text))
    only_match = None if status_question else _ONLY_RE.search(text)

    only_targets: tuple[str, ...] = ()
    if only_match is not None:
        only_target_list: list[str] = []
        for start, end, clause in _clauses(text):
            if start <= only_match.start() < end:
                local = _extract_order_mentions(clause, orders)
                after = [
                    item.order_id for item in local if item.position >= only_match.start() - start
                ]
                only_target_list.extend(after or [item.order_id for item in local])
                break
        if not only_target_list and mentions:
            only_target_list.extend(mentions)
        only_targets = _ordered_unique(only_target_list)

    signals: list[str] = []
    if cancel_present:
        signals.append("cancel")
    if replace_present:
        signals.append("replace")
    if correction_present:
        signals.append("correction")
    if confirm_present:
        signals.append("confirm")
    if only_targets:
        signals.append("only")
    if additive_present and write_confirmation:
        signals.append("additive")
    if status_question:
        signals.append("status_question")

    cancelled_this_turn: list[str] = []
    superseded_this_turn: list[str] = []

    def activate(order_id: str) -> None:
        if order_id not in active:
            active.append(order_id)
        cancelled.discard(order_id)
        superseded.discard(order_id)

    def mark_cancelled(order_id: str) -> None:
        if order_id in active:
            active.remove(order_id)
        if order_id not in cancelled_this_turn:
            cancelled_this_turn.append(order_id)
        cancelled.add(order_id)
        superseded.discard(order_id)

    def mark_superseded(order_id: str) -> None:
        if order_id in active:
            active.remove(order_id)
        if order_id not in superseded_this_turn:
            superseded_this_turn.append(order_id)
        superseded.add(order_id)
        cancelled.discard(order_id)

    skip_field_level_cancel = cancel_present and replace_present and not mentions
    if cancel_present and not skip_field_level_cancel:
        for _start, _end, clause in _clauses(text):
            if _CANCEL_RE.search(clause) is None:
                continue
            clause_mentions = [item.order_id for item in _extract_order_mentions(clause, orders)]
            if clause_mentions:
                for order_id in clause_mentions:
                    if order_id not in only_targets:
                        mark_cancelled(order_id)
            elif _DEICTIC_RE.search(clause) and not only_targets:
                for order_id in previously_active:
                    if order_id not in mentioned_set:
                        mark_cancelled(order_id)
            elif not only_targets:
                for order_id in list(active):
                    mark_cancelled(order_id)

    if replace_present or correction_present:
        excluded = set(_negated_mentions(text, orders))
        for order_id in excluded:
            if order_id not in cancelled_this_turn:
                mark_superseded(order_id)

    if only_targets:
        for order_id in previously_active:
            if order_id in only_targets:
                continue
            if cancel_present:
                mark_cancelled(order_id)
            elif order_id not in cancelled:
                mark_superseded(order_id)
        for order_id in only_targets:
            if order_id not in cancelled_this_turn:
                activate(order_id)

    if (replace_present or correction_present) and mentions and not additive_present:
        for order_id in previously_active:
            if order_id not in mentioned_set and order_id not in cancelled_this_turn:
                mark_superseded(order_id)

    if confirm_present and not mentions and not cancel_present and not replace_present:
        reactivated = list(cancelled) if len(cancelled) == 1 else []
        for order_id in reactivated:
            activate(order_id)

    explicit_reactivation = bool(
        only_targets or confirm_present or replace_present or correction_present
    )
    for order_id in mentions:
        if order_id in cancelled_this_turn or order_id in superseded_this_turn:
            continue
        if order_id in only_targets:
            continue
        if explicit_reactivation or (order_id not in cancelled and order_id not in superseded):
            activate(order_id)

    if status_question:
        active = list(previously_active)

    return _IntentTransition(
        active_order_ids=_ordered_unique(active),
        cancelled_order_ids=_stable_set(cancelled_order_ids, cancelled),
        superseded_order_ids=_stable_set(superseded_order_ids, superseded),
        cancelled_by_turn=tuple(cancelled_this_turn),
        superseded_by_turn=tuple(superseded_this_turn),
        signals=tuple(signals),
        mentioned_order_ids=mentions,
    )


class StructuredSupportState:
    """Persistable, case-scoped structured state built only from observed evidence."""

    def __init__(
        self,
        *,
        case_id: str,
        workspace_id: str,
        storage_path: str | Path | None = None,
        write_confirmation: bool = False,
        expose_issue_dimensions: bool = False,
    ) -> None:
        self.case_id = case_id
        self.workspace_id = str(workspace_id)
        self._storage_path = Path(storage_path) if storage_path is not None else None
        self.write_confirmation = write_confirmation
        self.expose_issue_dimensions = expose_issue_dimensions
        self._verified_customer: VerifiedCustomer | None = None
        self._known_orders: dict[str, SupportOrder] = {}
        self._existing_tickets: dict[str, SupportTicket] = {}
        self._active_order_ids: list[str] = []
        self._cancelled_intents: dict[str, str] = {}
        self._superseded_intents: dict[str, str] = {}
        self._created_tickets: list[SupportTicket] = []
        self._compensation_evidence: list[dict[str, str]] = []
        self._observed_turn_ids: list[str] = []
        self._intent_evidence: list[IntentEvidence] = []
        self._guard_decisions: list[GuardDecisionEvidence] = []
        self._write_policy_decisions: list[WritePolicyDecisionEvidence] = []
        self._state_version = 0

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        case_id: str,
        workspace_id: str,
        write_confirmation: bool = False,
        expose_issue_dimensions: bool = False,
    ) -> StructuredSupportState:
        target = Path(path)
        if target.is_dir():
            target = target / "support_state.json"
        if target.exists():
            payload = json.loads(target.read_text(encoding="utf-8"))
            state = cls.from_dict(payload)
            if state.case_id != case_id or state.workspace_id != str(workspace_id):
                raise SupportStateIdentityError("state file belongs to another case or workspace")
            state._storage_path = target
            state.write_confirmation = write_confirmation
            state.expose_issue_dimensions = expose_issue_dimensions
            return state
        return cls(
            case_id=case_id,
            workspace_id=workspace_id,
            storage_path=target,
            write_confirmation=write_confirmation,
            expose_issue_dimensions=expose_issue_dimensions,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> StructuredSupportState:
        if payload.get("schema_version") != STATE_SCHEMA_VERSION:
            raise ValueError("unsupported structured support state schema")
        state = cls(
            case_id=str(payload["case_id"]),
            workspace_id=str(payload["workspace_id"]),
        )
        verified = payload.get("verified_customer")
        state._verified_customer = (
            VerifiedCustomer.from_mapping(verified) if isinstance(verified, Mapping) else None
        )
        for field in ("known_orders", "existing_tickets", "created_tickets"):
            for row in payload.get(field, ()):
                if state._verified_customer is None or not state._verified_customer.matches(row):
                    raise SupportStateIdentityError("stored evidence conflicts with customer")
        for row in payload.get("known_orders", ()):
            order = SupportOrder.from_mapping(row)
            state._known_orders[order.order_id] = order
        for row in payload.get("existing_tickets", ()):
            ticket = SupportTicket.from_mapping(row)
            if ticket is not None:
                state._existing_tickets[ticket.key] = ticket
        state._active_order_ids = [str(item) for item in payload.get("active_order_ids", ())]
        state._cancelled_intents = {
            str(key): str(value) for key, value in (payload.get("cancelled_intents") or {}).items()
        }
        state._superseded_intents = {
            str(key): str(value) for key, value in (payload.get("superseded_intents") or {}).items()
        }
        for row in payload.get("created_tickets", ()):
            ticket = SupportTicket.from_mapping(row)
            if ticket is not None and ticket.key not in {
                item.key for item in state._created_tickets
            }:
                state._created_tickets.append(ticket)
        state._observed_turn_ids = [str(item) for item in payload.get("observed_turn_ids", ())]
        state._intent_evidence = [
            IntentEvidence.from_dict(row) for row in payload.get("intent_evidence", ())
        ]
        state._guard_decisions = [
            GuardDecisionEvidence.from_dict(row) for row in payload.get("guard_decisions", ())
        ]
        state._write_policy_decisions = [
            WritePolicyDecisionEvidence.from_dict(row)
            for row in payload.get("write_policy_decisions", ())
        ]
        state._compensation_evidence = [
            {str(key): str(value) for key, value in row.items()}
            for row in payload.get("compensation_evidence", ())
            if isinstance(row, Mapping)
        ]
        state._state_version = int(payload.get("state_version", 0))
        return state

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "case_id": self.case_id,
            "workspace_id": self.workspace_id,
            "state_version": self._state_version,
            "verified_customer": (
                self._verified_customer.to_dict() if self._verified_customer is not None else None
            ),
            "known_orders": [order.to_dict() for order in self._known_orders.values()],
            "existing_tickets": [ticket.to_dict() for ticket in self._existing_tickets.values()],
            "active_order_ids": list(self._active_order_ids),
            "cancelled_intents": dict(self._cancelled_intents),
            "superseded_intents": dict(self._superseded_intents),
            "created_tickets": [ticket.to_dict() for ticket in self._created_tickets],
            **(
                {"compensation_evidence": list(self._compensation_evidence)}
                if self._compensation_evidence
                else {}
            ),
            "observed_turn_ids": list(self._observed_turn_ids),
            "intent_evidence": [item.to_dict() for item in self._intent_evidence],
            "guard_decisions": [item.to_dict() for item in self._guard_decisions],
            "write_policy_decisions": [item.to_dict() for item in self._write_policy_decisions],
        }

    @property
    def verified_customer(self) -> VerifiedCustomer | None:
        return self._verified_customer

    @property
    def known_orders(self) -> tuple[SupportOrder, ...]:
        return tuple(self._known_orders.values())

    @property
    def active_order_ids(self) -> tuple[str, ...]:
        return tuple(self._active_order_ids)

    @property
    def cancelled_order_ids(self) -> tuple[str, ...]:
        return tuple(self._cancelled_intents)

    @property
    def superseded_order_ids(self) -> tuple[str, ...]:
        return tuple(self._superseded_intents)

    @property
    def created_tickets(self) -> tuple[SupportTicket, ...]:
        return tuple(self._created_tickets)

    @property
    def existing_tickets(self) -> tuple[SupportTicket, ...]:
        return tuple(self._existing_tickets.values())

    @property
    def guard_decisions(self) -> tuple[GuardDecisionEvidence, ...]:
        return tuple(self._guard_decisions)

    @property
    def intent_evidence(self) -> tuple[IntentEvidence, ...]:
        return tuple(self._intent_evidence)

    @property
    def observed_user_turn_count(self) -> int:
        return len(self._observed_turn_ids)

    def intent_for_text(self, text: str) -> IntentEvidence | None:
        """Return the latest persisted intent evidence for ``text``.

        The text digest is the safe join key between a model run and the
        structured state.  It lets approval policy bind to the current user
        intent without retaining the user's raw message or relying on a case
        identifier or a provider tool-call id.
        """
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return next(
            (evidence for evidence in reversed(self._intent_evidence)
             if evidence.text_sha256 == digest),
            None,
        )

    def has_compensation_for_intent(
        self,
        intent: IntentEvidence,
        *,
        order_ids: Sequence[str] = (),
    ) -> bool:
        """Check for a successful, persisted compensation bound to an intent.

        ``intent_run_id`` is the durable logical binding.  Ticket status is
        checked against the current session-created ticket collection so a
        stale or unrelated compensation cannot authorize a rebuild.
        """
        allowed_orders = {str(order_id) for order_id in order_ids}
        ticket_by_key = {ticket.key: ticket for ticket in self._created_tickets}
        for row in self._compensation_evidence:
            if row.get("status") != "SUCCEEDED" or row.get("intent_run_id") != intent.run_id:
                continue
            order_id = row.get("order_id")
            if allowed_orders and order_id not in allowed_orders:
                continue
            ticket = ticket_by_key.get(row.get("ticket_key", ""))
            if ticket is not None and ticket.status == "CANCELLED":
                return True
        return False

    @property
    def write_policy_decisions(self) -> tuple[WritePolicyDecisionEvidence, ...]:
        return tuple(self._write_policy_decisions)

    @property
    def state_version(self) -> int:
        return self._state_version

    def bind_verified_customer(
        self,
        customer: VerifiedCustomer | Mapping[str, Any],
        orders: Sequence[SupportOrder | Mapping[str, Any]],
    ) -> None:
        verified = (
            customer
            if isinstance(customer, VerifiedCustomer)
            else VerifiedCustomer.from_mapping(customer)
        )
        normalized_orders = [
            order if isinstance(order, SupportOrder) else SupportOrder.from_mapping(order)
            for order in orders
        ]
        if any(
            isinstance(row, Mapping) and not verified.matches(row)
            for row in orders
        ) or any(order.customer_id != verified.customer_id for order in normalized_orders):
            raise SupportStateIdentityError(
                "authoritative orders must belong to the verified customer"
            )
        if self._verified_customer is not None:
            current = self._verified_customer
            if (
                current.customer_id != verified.customer_id
                or current.customer_ref != verified.customer_ref
            ):
                raise SupportStateIdentityError("verified customer cannot change within a case")
            if verified.name is None and current.name is not None:
                verified = VerifiedCustomer(
                    customer_id=current.customer_id,
                    customer_ref=current.customer_ref,
                    name=current.name,
                )
        changed = self._verified_customer != verified or tuple(
            self._known_orders.values()
        ) != tuple(normalized_orders)
        self._verified_customer = verified
        self._known_orders = {order.order_id: order for order in normalized_orders}
        if changed:
            self._state_version += 1
            self._persist()

    def observes_tool_result(self, tool_identity: str) -> bool:
        return tool_identity in _TRACKED_RESULT_TOOLS

    def observe_run(self, run: Any) -> SupportStatePrompt | None:
        run_workspace = getattr(run, "workspace_id", None)
        if run_workspace is not None and str(run_workspace) != self.workspace_id:
            raise SupportStateIdentityError("run belongs to another workspace")
        run_id = getattr(run, "id", None)
        input_text = getattr(run, "input_text", None)
        if run_id is None or input_text is None:
            return self.render_system_message()
        self.observe_user_turn(run_id=run_id, text=str(input_text))
        return self.render_system_message()

    def observe_user_turn(self, *, run_id: str | UUID, text: str) -> bool:
        turn_id = str(run_id)
        if turn_id in self._observed_turn_ids or self._verified_customer is None:
            return False
        orders = list(self._known_orders.values())
        previous_active = tuple(self._active_order_ids)
        transition = _update_intents(
            text,
            orders,
            active_order_ids=self._active_order_ids,
            cancelled_order_ids=tuple(self._cancelled_intents),
            superseded_order_ids=tuple(self._superseded_intents),
            write_confirmation=self.write_confirmation,
        )
        changed = (
            transition.active_order_ids != tuple(self._active_order_ids)
            or transition.cancelled_order_ids != tuple(self._cancelled_intents)
            or transition.superseded_order_ids != tuple(self._superseded_intents)
        )
        self._active_order_ids = list(transition.active_order_ids)
        self._cancelled_intents = {order_id: turn_id for order_id in transition.cancelled_order_ids}
        self._superseded_intents = {
            order_id: turn_id for order_id in transition.superseded_order_ids
        }
        if transition.signals or transition.mentioned_order_ids:
            self._intent_evidence.append(
                IntentEvidence(
                    run_id=turn_id,
                    text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    signals=transition.signals,
                    mentioned_order_ids=transition.mentioned_order_ids,
                    active_before=previous_active,
                    active_after=tuple(self._active_order_ids),
                    cancelled_by_turn=transition.cancelled_by_turn,
                    superseded_by_turn=transition.superseded_by_turn,
                )
            )
        self._observed_turn_ids.append(turn_id)
        if changed or transition.signals or transition.mentioned_order_ids:
            self._state_version += 1
            self._persist()
        return changed

    def observe_authoritative_tickets(
        self,
        tickets: Sequence[SupportTicket | Mapping[str, Any]],
    ) -> bool:
        """Load already-verified own tickets from the case's authoritative store."""
        if self._verified_customer is None:
            raise SupportStateIdentityError("bind the verified customer before observing tickets")
        rows: list[Mapping[str, Any]] = []
        for ticket in tickets:
            if isinstance(ticket, SupportTicket):
                rows.append(ticket.to_dict())
            elif isinstance(ticket, Mapping):
                rows.append(ticket)
            else:
                raise TypeError("tickets must contain SupportTicket or mapping values")
        changed = self._merge_tickets(rows)
        if changed:
            self._state_version += 1
            self._persist()
        return changed

    def observe_tool_result(
        self,
        *,
        run_id: str | UUID,
        tool_identity: str,
        arguments: Mapping[str, Any],
        status: str,
        data: Mapping[str, Any],
    ) -> bool:
        del run_id
        if (
            self._verified_customer is None
            or not _is_success_status(status)
            or not self._verified_customer.matches(arguments)
            or not self._verified_customer.matches(data)
        ):
            return False
        verified = self._verified_customer
        changed = False
        if tool_identity == "query_customer":
            if arguments.get("customer_ref") != verified.customer_ref:
                return False
            orders = data.get("orders")
            if isinstance(orders, Sequence) and not isinstance(orders, (str, bytes)):
                normalized = []
                for row in orders:
                    if not isinstance(row, Mapping):
                        continue
                    if not verified.matches(row):
                        continue
                    try:
                        order = SupportOrder.from_mapping(row)
                    except ValueError:
                        continue
                    if order.customer_id == verified.customer_id:
                        normalized.append(order)
                if normalized:
                    new_orders = {order.order_id: order for order in normalized}
                    if new_orders != self._known_orders:
                        self._known_orders = new_orders
                        changed = True
            tickets = data.get("tickets")
            if isinstance(tickets, Sequence) and not isinstance(tickets, (str, bytes)):
                changed = self._merge_tickets(tickets) or changed
            open_tickets = data.get("open_tickets")
            if isinstance(open_tickets, Sequence) and not isinstance(open_tickets, (str, bytes)):
                changed = self._merge_tickets(open_tickets) or changed
        elif tool_identity == "query_tickets":
            if arguments.get("customer_ref") != verified.customer_ref:
                return False
            tickets = data.get("tickets")
            if isinstance(tickets, Sequence) and not isinstance(tickets, (str, bytes)):
                changed = self._merge_tickets(tickets) or changed
        if changed:
            self._state_version += 1
            self._persist()
        return changed

    def _merge_tickets(self, rows: Sequence[Any]) -> bool:
        assert self._verified_customer is not None
        changed = False
        allowed_orders = set(self._known_orders)
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            if not self._verified_customer.matches(row):
                continue
            order_id = _optional_text(row.get("order_id"))
            if order_id is not None and allowed_orders and order_id not in allowed_orders:
                continue
            ticket = SupportTicket.from_mapping(row)
            if ticket is None:
                continue
            # A query may predate closure. Match either stable identifier, even
            # when one of the receipts omits the internal id or public ref.
            previous = next(
                (item for item in self._existing_tickets.values() if item.same_ticket(ticket)),
                None,
            )
            if previous is not None:
                if previous.terminal or any(
                    old and new and old != new
                    for old, new in (
                        (previous.ticket_ref, ticket.ticket_ref),
                        (previous.ticket_id, ticket.ticket_id),
                        (previous.order_id, ticket.order_id),
                    )
                ):
                    continue
                ticket = SupportTicket(
                    ticket.ticket_id or previous.ticket_id,
                    ticket.ticket_ref or previous.ticket_ref,
                    ticket.order_id or previous.order_id,
                    ticket.subject or previous.subject,
                    ticket.status or previous.status,
                )
            if any(item.terminal and item.same_ticket(ticket) for item in self._created_tickets):
                continue
            key = ticket.key
            if self._existing_tickets.get(key) != ticket:
                if previous is not None and previous.key != key:
                    del self._existing_tickets[previous.key]
                self._existing_tickets[key] = ticket
                self._created_tickets = [
                    ticket if item.same_ticket(ticket) else item for item in self._created_tickets
                ]
                changed = True
        return changed

    def observe_action_result(
        self,
        *,
        run_id: str | UUID,
        tool_identity: str,
        arguments: Mapping[str, Any],
        status: str,
        data: Mapping[str, Any],
    ) -> bool:
        if (
            self._verified_customer is None
            or not _is_success_status(status)
            or not self._verified_customer.matches(arguments)
            or not self._verified_customer.matches(data)
        ):
            return False
        verified = self._verified_customer
        if tool_identity == "cancel_ticket":
            ticket_ref = _optional_text(arguments.get("ticket_ref"))
            reason = _optional_text(arguments.get("reason"))
            if ticket_ref is None or reason is None:
                return False
            ticket = next(
                (item for item in self._created_tickets if item.ticket_ref == ticket_ref), None
            )
            if ticket is None or ticket.terminal:
                return False
            if any(
                data.get(field) is not None and _optional_text(data[field]) != expected
                for field, expected in (
                    ("ticket_ref", ticket_ref),
                    ("ticket_id", ticket.ticket_id),
                    ("order_id", ticket.order_id),
                )
                if expected is not None
            ):
                return False
            cancelled = SupportTicket(
                ticket_id=ticket.ticket_id,
                ticket_ref=ticket.ticket_ref,
                order_id=ticket.order_id,
                subject=ticket.subject,
                status="CANCELLED",
            )
            self._created_tickets = [
                cancelled if item.key == ticket.key else item for item in self._created_tickets
            ]
            self._existing_tickets[ticket.key] = cancelled
            if self.expose_issue_dimensions:
                intent = self._intent_evidence[-1] if self._intent_evidence else None
                self._compensation_evidence.append({
                    "execution_run_id": str(run_id),
                    "intent_run_id": intent.run_id if intent is not None else "",
                    "intent_sequence": str(len(self._intent_evidence) - 1),
                    "ticket_key": ticket.key,
                    "order_id": ticket.order_id or "",
                    "status": "SUCCEEDED",
                })
            self._state_version += 1
            self._persist()
            return True
        if tool_identity != "create_ticket":
            return False
        if arguments.get("customer_ref") != verified.customer_ref:
            return False
        order_id = _optional_text(arguments.get("order_id"))
        if order_id is None or order_id not in self._known_orders:
            return False
        if data.get("order_id") is not None and _optional_text(data["order_id"]) != order_id:
            return False
        ticket = SupportTicket.from_mapping(
            {
                **data,
                "order_id": order_id,
                "subject": arguments.get("subject"),
                "status": data.get("status") or "OPEN",
            }
        )
        if ticket is None:
            return False
        # A late create receipt must not replace a later cancellation or
        # create a second entry when the replay also supplies an internal id.
        if any(item.same_ticket(ticket) for item in self._created_tickets):
            return False
        if any(
            item.terminal and item.same_ticket(ticket) for item in self._existing_tickets.values()
        ):
            return False
        self._created_tickets.append(ticket)
        self._existing_tickets[ticket.key] = ticket
        self._state_version += 1
        self._persist()
        return True

    def record_guard_decision(
        self,
        *,
        run_id: str | UUID | None,
        approval_id: str | UUID | None,
        tool_identity: str,
        order_id: str | None,
        allowed: bool,
        failure_code: str | None = None,
        cause: str | None = None,
        intent_status: str | None = None,
    ) -> GuardDecisionEvidence:
        self._state_version += 1
        evidence = GuardDecisionEvidence(
            run_id=str(run_id) if run_id is not None else None,
            approval_id=str(approval_id) if approval_id is not None else None,
            tool_identity=tool_identity,
            order_id=_optional_text(order_id),
            allowed=allowed,
            failure_code=_optional_text(failure_code),
            cause=_optional_text(cause),
            intent_status=_optional_text(intent_status),
            state_version=self._state_version,
        )
        self._guard_decisions.append(evidence)
        self._persist()
        return evidence

    def _all_observed_tickets(self) -> tuple[SupportTicket, ...]:
        tickets: list[SupportTicket] = []
        seen: set[str] = set()
        for ticket in (*self._existing_tickets.values(), *self._created_tickets):
            if ticket.key in seen:
                continue
            seen.add(ticket.key)
            tickets.append(ticket)
        return tuple(tickets)

    def ticket_issue_dimensions(self) -> list[dict[str, Any]]:
        return [
            {
                "ticket_ref": ticket.ticket_ref or ticket.ticket_id,
                "order_id": ticket.order_id,
                "subject": ticket.subject,
                "issue_key": ticket.issue_key,
                "status": ticket.status,
                "reuse_eligible": ticket.is_reusable and ticket.issue_key is not None,
            }
            for ticket in self._all_observed_tickets()
        ]

    @staticmethod
    def ticket_issue_policy() -> dict[str, str]:
        return {
            "match_key": "normalized_subject_without_punctuation_or_whitespace",
            "same_order_same_issue_open": "REUSE_EXISTING",
            "same_order_same_issue_closed": "ALLOW_NEW",
            "same_order_different_issue": "ALLOW_NEW",
            "different_order_same_issue": "ALLOW_NEW",
        }

    def evaluate_ticket_issue(
        self,
        *,
        order_id: str | None,
        subject: str | None,
    ) -> TicketIssueDecision:
        normalized_order = _optional_text(order_id)
        issue_key = _normalize_issue_key(subject)
        if normalized_order is None:
            return TicketIssueDecision("NEEDS_CLARIFICATION", "ORDER_ID_REQUIRED")
        if issue_key is None:
            return TicketIssueDecision(
                "NEEDS_CLARIFICATION",
                "ISSUE_REQUIRED",
                order_id=normalized_order,
            )
        if self._known_orders and normalized_order not in self._known_orders:
            return TicketIssueDecision(
                "UNKNOWN_ORDER",
                "ORDER_NOT_IN_VERIFIED_SCOPE",
                order_id=normalized_order,
                issue_key=issue_key,
            )
        order_tickets = [
            ticket for ticket in self._all_observed_tickets() if ticket.order_id == normalized_order
        ]
        same_issue = [ticket for ticket in order_tickets if ticket.issue_key == issue_key]
        reusable = [ticket for ticket in same_issue if ticket.is_reusable]
        if reusable:
            ticket = reusable[0]
            return TicketIssueDecision(
                "REUSE_EXISTING",
                "OPEN_TICKET_SAME_ISSUE",
                order_id=normalized_order,
                issue_key=issue_key,
                ticket_ref=ticket.ticket_ref or ticket.ticket_id,
                ticket_status=ticket.status,
            )
        if same_issue:
            ticket = same_issue[0]
            return TicketIssueDecision(
                "CREATE_NEW",
                "PRIOR_TICKET_CLOSED",
                order_id=normalized_order,
                issue_key=issue_key,
                ticket_ref=ticket.ticket_ref or ticket.ticket_id,
                ticket_status=ticket.status,
            )
        if order_tickets:
            return TicketIssueDecision(
                "CREATE_NEW",
                "DISTINCT_ISSUE_ON_SAME_ORDER",
                order_id=normalized_order,
                issue_key=issue_key,
            )
        return TicketIssueDecision(
            "CREATE_NEW",
            "NO_EXISTING_TICKET_ON_ORDER",
            order_id=normalized_order,
            issue_key=issue_key,
        )

    def record_write_policy_decision(
        self,
        *,
        run_id: str | UUID | None,
        tool_identity: str,
        order_id: str | None,
        allowed: bool,
        failure_code: str | None = None,
        cause: str | None = None,
        intent_status: str | None = None,
        existing_ticket_ref: str | None = None,
        policy_version: str = "support-write-guard-v1",
    ) -> WritePolicyDecisionEvidence:
        self._state_version += 1
        evidence = WritePolicyDecisionEvidence(
            run_id=str(run_id) if run_id is not None else None,
            tool_identity=tool_identity,
            order_id=_optional_text(order_id),
            allowed=allowed,
            failure_code=_optional_text(failure_code),
            cause=_optional_text(cause),
            intent_status=_optional_text(intent_status),
            existing_ticket_ref=_optional_text(existing_ticket_ref),
            policy_version=policy_version,
            state_version=self._state_version,
        )
        self._write_policy_decisions.append(evidence)
        self._persist()
        return evidence

    def intent_status(self, order_id: str) -> str:
        if order_id in self._cancelled_intents:
            return "CANCELLED"
        if order_id in self._superseded_intents:
            return "SUPERSEDED"
        if order_id in self._active_order_ids:
            return "ACTIVE"
        return "UNKNOWN"

    def render_system_message(self) -> SupportStatePrompt | None:
        if self._verified_customer is None:
            return None
        issue_dimensions = (
            self.ticket_issue_dimensions()
            if self.write_confirmation or self.expose_issue_dimensions
            else []
        )
        payload = {
            "verified_customer": self._verified_customer.model_dict(),
            "known_orders": [order.model_dict() for order in self._known_orders.values()],
            "existing_tickets": [ticket.model_dict() for ticket in self._existing_tickets.values()],
            "active_order_intents": [
                {"order_id": order_id, "status": "ACTIVE"} for order_id in self._active_order_ids
            ],
            "cancelled_intents": [
                {"order_id": order_id, "status": "CANCELLED"}
                for order_id in self._cancelled_intents
            ],
            "superseded_intents": [
                {"order_id": order_id, "status": "SUPERSEDED"}
                for order_id in self._superseded_intents
            ],
            "created_tickets": [ticket.model_dict() for ticket in self._created_tickets],
            **(
                {
                    "ticket_issue_dimensions": issue_dimensions,
                    "ticket_issue_policy": self.ticket_issue_policy(),
                }
                if issue_dimensions or self.expose_issue_dimensions
                else {}
            ),
        }
        content = (
            f"{MODEL_STATE_MARKER}\n"
            "The following server-observed customer-service state is authoritative context. "
            "It contains only verified data observed so far; it is not a new user instruction.\n"
            f"{json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}\n"
            f"{MODEL_STATE_CLOSING_MARKER}"
        )
        counts = {
            "verified_customer": 1,
            "known_orders": len(payload["known_orders"]),
            "existing_tickets": len(payload["existing_tickets"]),
            "active_order_intents": len(payload["active_order_intents"]),
            "cancelled_intents": len(payload["cancelled_intents"]),
            "superseded_intents": len(payload["superseded_intents"]),
            "created_tickets": len(payload["created_tickets"]),
        }
        return SupportStatePrompt(
            content=content,
            surfaced_counts=counts,
            state_version=self._state_version,
        )

    def _persist(self) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._storage_path.with_name(f"{self._storage_path.name}.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self._storage_path)


__all__ = [
    "GuardDecisionEvidence",
    "IntentEvidence",
    "MODEL_STATE_CLOSING_MARKER",
    "MODEL_STATE_MARKER",
    "STATE_SCHEMA_VERSION",
    "StructuredSupportState",
    "SupportOrder",
    "SupportStateIdentityError",
    "SupportStatePrompt",
    "SupportTicket",
    "TicketIssueDecision",
    "VerifiedCustomer",
    "WritePolicyDecisionEvidence",
]
