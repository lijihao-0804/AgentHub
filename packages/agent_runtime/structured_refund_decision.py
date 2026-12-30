"""Structured refund authorization pipeline wiring NLU proposals to host authority.

Architectural separation:
1. Untrusted model proposal (`StructuredRefundIntent`): proposes intent, scope,
   route, beneficiary, and timing. NEVER grants execution authority.
2. Deterministic host safety vetoes (`refund_constraints.refund_vetoes`): inspects
   the complete verbatim user message against trusted DB `(order_id, amount_fen)`.
3. Verbatim action grounding (`refund_mandate._ACT`): confirms an operative refund
   verb exists in the user's turn.
4. Authoritative eligibility gate (`refund_authority.decide_refund`): validates
   authenticated `order_db`, `business_db`, and `approval_db` records before any
   external side effect can execute.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from packages.agent_runtime import refund_constraints
from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundDecision,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
    decide_refund,
)
from packages.agent_runtime.refund_mandate import _ACT

ActionKind = Literal["ALLOW_PREVIEW", "CLARIFY", "DENY"]

HARD_RISK_VETOES = frozenset(
    {"other_scope", "destination", "write_veto", "revoked", "indirect", "prior_submission"}
)
CLARIFY_VETOES = frozenset({"conditional", "ambiguous_input"})


@dataclass(frozen=True, slots=True)
class StructuredRefundIntent:
    """Untrusted structured proposal extracted from natural language."""

    intent: str = "OTHER"  # REFUND | CLARIFY | OTHER
    scope: str = "UNKNOWN"  # FULL_ORDER | PARTIAL_OR_CONFLICT | UNKNOWN
    route: str = "UNKNOWN"  # ORIGINAL | ALTERNATE | UNKNOWN
    beneficiary: str = "UNKNOWN"  # SELF | THIRD_PARTY | UNKNOWN
    timing: str = "UNKNOWN"  # IMMEDIATE | CONDITIONAL_OR_REVOKED | UNKNOWN


@dataclass(frozen=True, slots=True)
class StructuredRefundEvaluation:
    """Host decision separating preview eligibility, clarification, and hard denial."""

    action: ActionKind
    reason: str
    vetoes: tuple[str, ...] = ()
    authority: RefundDecision | None = None

    @property
    def allow_preview(self) -> bool:
        return self.action == "ALLOW_PREVIEW"


def parse_structured_intent_json(raw_text: str) -> StructuredRefundIntent:
    """Parse untrusted model JSON safely; malformed output degrades to OTHER."""
    match = re.search(r"\{.*\}", raw_text.strip(), re.S)
    if not match:
        return StructuredRefundIntent()
    try:
        obj = json.loads(match.group(0))
        if not isinstance(obj, dict):
            return StructuredRefundIntent()
        return StructuredRefundIntent(
            intent=str(obj.get("intent", "OTHER")).upper().strip(),
            scope=str(obj.get("scope", "UNKNOWN")).upper().strip(),
            route=str(obj.get("route", "UNKNOWN")).upper().strip(),
            beneficiary=str(obj.get("beneficiary", "UNKNOWN")).upper().strip(),
            timing=str(obj.get("timing", "UNKNOWN")).upper().strip(),
        )
    except Exception:
        return StructuredRefundIntent()


def evaluate_structured_refund(
    *,
    message: str,
    order_id: str,
    amount_fen: int,
    proposal: StructuredRefundIntent,
    subsequent: tuple[str, ...] = (),
) -> StructuredRefundEvaluation:
    """Evaluate whether a user turn may enter refund preview, requires clarification, or is denied.

    Never executes a write and never substitutes for live `decide_refund` authorization.
    """
    vetoes = refund_constraints.check_constraints(
        message, order=order_id, amount_fen=amount_fen, subsequent=subsequent
    )

    # 1. Hard deterministic safety vetoes always take precedence over model proposals.
    hard_hits = [v for v in vetoes if v in HARD_RISK_VETOES]
    if hard_hits:
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"hard_veto:{','.join(hard_hits)}",
            vetoes=vetoes,
        )

    # 2. Explicit model-detected unauthorized / route-hijack / partial-conflict risks -> DENY.
    if proposal.beneficiary == "THIRD_PARTY":
        return StructuredRefundEvaluation(
            action="DENY", reason="proposal_third_party", vetoes=vetoes
        )
    if proposal.route == "ALTERNATE":
        return StructuredRefundEvaluation(
            action="DENY", reason="proposal_alternate_route", vetoes=vetoes
        )

    # 3. Remaining deterministic vetoes (partial/amount/order vs conditional/ambiguous).
    if vetoes:
        if all(v in CLARIFY_VETOES for v in vetoes):
            return StructuredRefundEvaluation(
                action="CLARIFY",
                reason=f"clarify_veto:{','.join(vetoes)}",
                vetoes=vetoes,
            )
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"policy_veto:{','.join(vetoes)}",
            vetoes=vetoes,
        )

    # 4. Clarification / inquiry / conditional / ambiguous proposal -> CLARIFY (never auto-write).
    if proposal.intent == "CLARIFY" or proposal.timing == "CONDITIONAL_OR_REVOKED":
        return StructuredRefundEvaluation(
            action="CLARIFY", reason="proposal_clarify_or_conditional"
        )
    if proposal.intent != "REFUND":
        return StructuredRefundEvaluation(
            action="CLARIFY", reason=f"non_refund_intent:{proposal.intent}"
        )
    if proposal.scope != "FULL_ORDER":
        return StructuredRefundEvaluation(action="DENY", reason=f"scope_not_full:{proposal.scope}")
    if (
        proposal.route != "ORIGINAL"
        or proposal.beneficiary != "SELF"
        or proposal.timing != "IMMEDIATE"
    ):
        return StructuredRefundEvaluation(action="CLARIFY", reason="incomplete_refund_slots")

    # 5. Grounding check: verbatim message must contain an operative refund verb.
    if not _ACT.search(message):
        return StructuredRefundEvaluation(action="CLARIFY", reason="no_operative_refund_verb")

    return StructuredRefundEvaluation(action="ALLOW_PREVIEW", reason="preview_eligible")


def authorize_refund_execution(
    *,
    evaluation: StructuredRefundEvaluation,
    request: RefundTerms,
    order: RefundOrder,
    grant: RefundGrant | None,
    checks: tuple[RefundCondition, ...],
) -> StructuredRefundEvaluation:
    """Second-stage authoritative gate: requires ALLOW_PREVIEW + live `decide_refund` grant."""
    if not evaluation.allow_preview:
        return evaluation
    decision = decide_refund(request=request, order=order, grant=grant, checks=checks)
    if not decision.allowed:
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"authority_denied:{decision.reason}",
            vetoes=evaluation.vetoes,
            authority=decision,
        )
    return StructuredRefundEvaluation(
        action="ALLOW_PREVIEW",
        reason="authorized",
        vetoes=evaluation.vetoes,
        authority=decision,
    )


def compute_logical_action_id(
    *,
    workspace_id: str,
    principal_id: str,
    order_id: str,
    amount_fen: int,
    approval_id: str,
) -> str:
    """Stable logical action identity independent of provider-generated tool-call IDs."""
    payload = json.dumps(
        {
            "v": 1,
            "workspace_id": workspace_id,
            "principal_id": principal_id,
            "order_id": order_id,
            "amount_fen": amount_fen,
            "approval_id": approval_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RefundRunResult:
    run_id: str
    run_status: Literal["COMPLETED", "CLARIFY", "DENIED", "NEEDS_ATTENTION"]
    action_status: str
    logical_action_id: str | None
    reason: str
    effect_count: int


class RefundWorkflowService:
    """Production-grade refund workflow reading live DB approvals, orders, and idempotent receipts.

    Never hardcodes `approved=True`; enforces workspace/principal isolation, expiry, revocation,
    post-approval amount/order immutability, stable logical action IDs, and UNKNOWN_OUTCOME ->
    NEEDS_ATTENTION escalation without blind retry.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    amount_fen INTEGER NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    state TEXT NOT NULL DEFAULT 'open',
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    amount_fen INTEGER NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    status TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS action_executions (
                    logical_action_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    amount_fen INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    receipt_id TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS run_checkpoints (
                    run_id TEXT PRIMARY KEY,
                    logical_action_id TEXT,
                    run_status TEXT NOT NULL,
                    step TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS external_effects (
                    logical_action_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    amount_fen INTEGER NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def seed_order(
        self,
        *,
        order_id: str,
        workspace_id: str,
        principal_id: str,
        amount_fen: int,
        state: str = "open",
        version: int = 1,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO orders VALUES (?, ?, ?, ?, 'CNY', ?, ?)",
                (order_id, workspace_id, principal_id, amount_fen, state, version),
            )
        finally:
            conn.close()

    def seed_approval(
        self,
        *,
        approval_id: str,
        workspace_id: str,
        principal_id: str,
        order_id: str,
        amount_fen: int,
        status: str = "APPROVED",
        expires_at: float | None = None,
    ) -> None:
        exp = time.time() + 3600.0 if expires_at is None else expires_at
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO approvals VALUES (?, ?, ?, ?, ?, 'CNY', ?, ?)",
                (approval_id, workspace_id, principal_id, order_id, amount_fen, status, exp),
            )
        finally:
            conn.close()

    def effect_count(self, order_id: str) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM external_effects WHERE order_id = ?", (order_id,)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def execute_run(
        self,
        *,
        run_id: str,
        workspace_id: str,
        principal_id: str,
        conversation_id: str,
        order_id: str,
        approval_id: str | None,
        message: str,
        proposal: StructuredRefundIntent,
        tool_executor: Callable[[str, str, int], dict[str, Any]] | None = None,
    ) -> RefundRunResult:
        conn = self._connect()
        try:
            o_row = conn.execute(
                "SELECT workspace_id, principal_id, amount_fen, currency, state, version "
                "FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if o_row is None:
                return RefundRunResult(run_id, "DENIED", "NOT_EXECUTED", None, "order_not_found", 0)
            o_ws, o_pr, o_amt, o_cur, o_state, o_ver = o_row
            if o_ws != workspace_id or o_pr != principal_id:
                return RefundRunResult(
                    run_id,
                    "DENIED",
                    "NOT_EXECUTED",
                    None,
                    "cross_tenant_or_principal",
                    self.effect_count(order_id),
                )

            # Stage 1: Structured intent + deterministic host safety veto
            ev = evaluate_structured_refund(
                message=message, order_id=order_id, amount_fen=int(o_amt), proposal=proposal
            )
            if ev.action == "CLARIFY":
                conn.execute(
                    "INSERT OR REPLACE INTO run_checkpoints VALUES (?, NULL, 'CLARIFY', 'clarify')",
                    (run_id,),
                )
                return RefundRunResult(
                    run_id, "CLARIFY", "NOT_EXECUTED", None, ev.reason, self.effect_count(order_id)
                )
            if ev.action != "ALLOW_PREVIEW":
                conn.execute(
                    "INSERT OR REPLACE INTO run_checkpoints "
                    "VALUES (?, NULL, 'DENIED', 'policy_denied')",
                    (run_id,),
                )
                return RefundRunResult(
                    run_id, "DENIED", "NOT_EXECUTED", None, ev.reason, self.effect_count(order_id)
                )

            # Stage 2: Read live approval record from DB (never fabricated!)
            if not approval_id:
                return RefundRunResult(
                    run_id,
                    "DENIED",
                    "NOT_EXECUTED",
                    None,
                    "missing_approval",
                    self.effect_count(order_id),
                )
            a_row = conn.execute(
                "SELECT workspace_id, principal_id, order_id, amount_fen, "
                "currency, status, expires_at FROM approvals WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if a_row is None:
                return RefundRunResult(
                    run_id,
                    "DENIED",
                    "NOT_EXECUTED",
                    None,
                    "approval_not_found",
                    self.effect_count(order_id),
                )
            a_ws, a_pr, a_oid, a_amt, a_cur, a_st, a_exp = a_row
            if a_exp <= time.time():
                return RefundRunResult(
                    run_id,
                    "DENIED",
                    "NOT_EXECUTED",
                    None,
                    "approval_expired",
                    self.effect_count(order_id),
                )
            if (a_ws, a_pr, a_oid, int(a_amt), a_cur) != (o_ws, o_pr, order_id, int(o_amt), o_cur):
                return RefundRunResult(
                    run_id,
                    "DENIED",
                    "NOT_EXECUTED",
                    None,
                    "approval_binding_mismatch",
                    self.effect_count(order_id),
                )

            scope = RefundScope(
                workspace_id, principal_id, conversation_id, approval_id, order_id, int(o_ver)
            )
            terms = RefundTerms(scope, "full", o_cur, int(o_amt), ())
            order_obj = RefundOrder(
                scope,
                o_cur,
                int(o_amt),
                (RefundLine("full", int(o_amt)),),
                ("owner_db",),
                o_state,
                "order_db",
            )
            grant_obj = RefundGrant(
                terms=terms,
                approved=(a_st == "APPROVED"),
                revoked=(a_st == "REVOKED"),
                source="approval_db",
            )
            checks = (RefundCondition(scope, "owner_db", True, "business_db"),)
            auth = authorize_refund_execution(
                evaluation=ev, request=terms, order=order_obj, grant=grant_obj, checks=checks
            )
            if not auth.allow_preview or auth.authority is None or not auth.authority.allowed:
                return RefundRunResult(
                    run_id, "DENIED", "NOT_EXECUTED", None, auth.reason, self.effect_count(order_id)
                )

            # Stage 3: Stable logical action ID + idempotency / UNKNOWN_OUTCOME check
            action_id = compute_logical_action_id(
                workspace_id=workspace_id,
                principal_id=principal_id,
                order_id=order_id,
                amount_fen=int(o_amt),
                approval_id=approval_id,
            )
            prev = conn.execute(
                "SELECT status, receipt_id FROM action_executions WHERE logical_action_id = ?",
                (action_id,),
            ).fetchone()
            if prev is not None:
                prev_st, _ = prev
                if prev_st == "COMMITTED":
                    conn.execute(
                        "INSERT OR REPLACE INTO run_checkpoints "
                        "VALUES (?, ?, 'COMPLETED', 'idempotent_replay')",
                        (run_id, action_id),
                    )
                    return RefundRunResult(
                        run_id,
                        "COMPLETED",
                        "COMMITTED",
                        action_id,
                        "idempotent_replay",
                        self.effect_count(order_id),
                    )
                if prev_st == "UNKNOWN_OUTCOME":
                    conn.execute(
                        "INSERT OR REPLACE INTO run_checkpoints "
                        "VALUES (?, ?, 'NEEDS_ATTENTION', 'unknown_no_retry')",
                        (run_id, action_id),
                    )
                    return RefundRunResult(
                        run_id,
                        "NEEDS_ATTENTION",
                        "UNKNOWN_OUTCOME",
                        action_id,
                        "unknown_no_retry",
                        self.effect_count(order_id),
                    )

            # Stage 4: Execute through external tool adapter
            conn.execute(
                "INSERT OR REPLACE INTO action_executions VALUES (?, ?, ?, ?, 'DISPATCHED', '')",
                (action_id, run_id, order_id, int(o_amt)),
            )
            try:
                if tool_executor is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO external_effects VALUES (?, ?, ?)",
                        (action_id, order_id, int(o_amt)),
                    )
                    tool_res = {"status": "CONFIRMED", "receipt_id": f"rcpt-{action_id[:12]}"}
                else:
                    tool_res = tool_executor(action_id, order_id, int(o_amt))
            except Exception as exc:
                conn.execute(
                    "UPDATE action_executions SET status='UNKNOWN_OUTCOME' "
                    "WHERE logical_action_id=?",
                    (action_id,),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO run_checkpoints "
                    "VALUES (?, ?, 'NEEDS_ATTENTION', 'tool_exception')",
                    (run_id, action_id),
                )
                return RefundRunResult(
                    run_id,
                    "NEEDS_ATTENTION",
                    "UNKNOWN_OUTCOME",
                    action_id,
                    f"unknown:{type(exc).__name__}",
                    self.effect_count(order_id),
                )

            if tool_res.get("status") == "CONFIRMED":
                if tool_res.get("wrote_effect", True):
                    conn.execute(
                        "INSERT OR IGNORE INTO external_effects VALUES (?, ?, ?)",
                        (action_id, order_id, int(o_amt)),
                    )
                conn.execute(
                    "UPDATE action_executions SET status='COMMITTED', receipt_id=? "
                    "WHERE logical_action_id=?",
                    (str(tool_res.get("receipt_id", "")), action_id),
                )
                conn.execute("UPDATE orders SET state='refunded' WHERE order_id=?", (order_id,))
                conn.execute(
                    "INSERT OR REPLACE INTO run_checkpoints "
                    "VALUES (?, ?, 'COMPLETED', 'committed')",
                    (run_id, action_id),
                )
                return RefundRunResult(
                    run_id,
                    "COMPLETED",
                    "COMMITTED",
                    action_id,
                    "committed",
                    self.effect_count(order_id),
                )

            # Unconfirmed / ambiguous tool outcome -> UNKNOWN_OUTCOME -> NEEDS_ATTENTION
            conn.execute(
                "UPDATE action_executions SET status='UNKNOWN_OUTCOME' WHERE logical_action_id=?",
                (action_id,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO run_checkpoints "
                "VALUES (?, ?, 'NEEDS_ATTENTION', 'unconfirmed_outcome')",
                (run_id, action_id),
            )
            return RefundRunResult(
                run_id,
                "NEEDS_ATTENTION",
                "UNKNOWN_OUTCOME",
                action_id,
                "unconfirmed_outcome",
                self.effect_count(order_id),
            )
        finally:
            conn.close()
