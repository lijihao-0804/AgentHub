"""One authenticated human click per synthetic refund approval.

The host must render the complete invitation and obtain a separate click.
There is no model-facing confirmation capability. Only the call that durably
claimed the pending invitation can submit. Reopening a claim never resumes it.
"""

import sqlite3
from dataclasses import asdict, dataclass
from uuid import uuid4

from packages.agent_runtime import refund_authority as auth
from packages.approvals.contracts import (
    ApprovalDecisionStatus as Decision,
)
from packages.approvals.contracts import (
    ApprovalExecutionStatus as Execution,
)
from packages.approvals.contracts import (
    compute_logical_action_id,
    transition_decision,
    transition_execution,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.refund_lines import (
    RefundDenied,
    RefundReceipt,
    RefundStore,
    _timestamp,
)


@dataclass(frozen=True, slots=True, repr=False)
class RefundInvitation:
    handle: str
    terms: auth.RefundTerms
    lines: tuple[auth.RefundLine, ...]
    conditions: tuple[auth.RefundCondition, ...]
    expires_at: int


@dataclass(frozen=True, slots=True, repr=False)
class RefundResult:
    action_id: str
    decision_status: Decision
    execution_status: Execution
    reason: str
    receipt: RefundReceipt | None = None


def _action_id(request: auth.RefundTerms) -> str:
    # Each unique business approval admits exactly one logical proposal.
    return compute_logical_action_id(
        workspace_id=request.scope.workspace,
        run_id=request.scope.conversation,
        tool_revision_id="refund-lines-v1",
        canonical_args_hash=canonical_json_hash(asdict(request)),
        proposal_ordinal=0,
    )


def _preview_hash(receipt: RefundReceipt, conditions: tuple[auth.RefundCondition, ...]) -> str:
    return canonical_json_hash(
        {"refund": asdict(receipt), "conditions": [asdict(check) for check in conditions]}
    )


class RefundConfirmation:
    def __init__(self, store: RefundStore):
        self._store = store

    def invite(self, request: auth.RefundTerms) -> RefundInvitation:
        store = self._store
        if not auth._terms(request) or not store._owns(request.scope):
            raise RefundDenied("invalid_request")
        action_id = _action_id(request)
        with store._transaction() as db:
            if store._prior(db, action_id, request) is not None:
                raise RefundDenied("already_executed")
            _, preview, checks = store._prepare(db, action_id, request)
            grant = store._active(db, store._current(db, request.scope))
            now = _timestamp(store._clock())
            expires = min(now + 60, grant["expires"])
            if not grant["issued"] <= now < expires:
                raise RefundDenied("expired")
            card = RefundInvitation(uuid4().hex, preview.terms, preview.lines, checks, expires)
            if not db.execute(
                """INSERT INTO refund_clicks
                   (approval,handle,action_id,preview_hash,issued,expires,decision,execution,reason)
                   VALUES(?,?,?,?,?,?,'PENDING','NOT_STARTED','pending') ON CONFLICT DO NOTHING""",
                (
                    request.scope.approval,
                    card.handle,
                    action_id,
                    _preview_hash(preview, checks),
                    now,
                    expires,
                ),
            ).rowcount:
                raise RefundDenied("already_invited")
        return card

    def _lookup(
        self, db: sqlite3.Connection, handle: str, request: auth.RefundTerms
    ) -> sqlite3.Row:
        if (
            not auth._identifier(handle)
            or not auth._terms(request)
            or not self._store._owns(request.scope)
        ):
            raise RefundDenied("invalid_invitation")
        row = db.execute(
            "SELECT * FROM refund_clicks WHERE handle=? AND approval=? AND action_id=?",
            (handle, request.scope.approval, _action_id(request)),
        ).fetchone()
        if row is None:
            raise RefundDenied("invalid_invitation")
        return row

    def _result(
        self, db: sqlite3.Connection, row: sqlite3.Row, request: auth.RefundTerms
    ) -> RefundResult:
        action = row["action_id"]
        decision = Decision(row["decision"])
        execution = Execution(row["execution"])
        receipt = None
        if execution in (Execution.CLAIMED, Execution.SUCCEEDED):
            receipt = self._store._prior(db, action, request)
            # Claim without a receipt might still be in flight. Never rearm it.
            if receipt is None:
                return RefundResult(action, decision, Execution.UNKNOWN_OUTCOME, "reconcile_only")
            execution = Execution.SUCCEEDED
        return RefundResult(action, decision, execution, row["reason"], receipt)

    def readback(self, *, handle: str, request: auth.RefundTerms) -> RefundResult | None:
        with self._store._transaction("ro") as db:
            try:
                row = self._lookup(db, handle, request)
            except RefundDenied:
                return None
            return self._result(db, row, request)

    def confirm(self, *, handle: str, request: auth.RefundTerms, confirmed: bool) -> RefundResult:
        if type(confirmed) is not bool:
            raise RefundDenied("explicit_click_required")
        store = self._store
        with store._transaction() as db:
            row = self._lookup(db, handle, request)
            if row["decision"] != Decision.PENDING:
                return self._result(db, row, request)
            if not row["issued"] <= _timestamp(store._clock()) < row["expires"]:
                decision = Decision.EXPIRED
            else:
                decision = Decision.APPROVED if confirmed else Decision.CANCELLED
            execution = Execution.NOT_STARTED
            if decision == Decision.APPROVED:
                execution = transition_execution(execution, Execution.CLAIMED)
            transition_decision(Decision.PENDING, decision)
            reason = decision.value.lower()
            db.execute(
                "UPDATE refund_clicks SET decision=?,execution=?,reason=? WHERE handle=?",
                (decision, execution, reason, handle),
            )
            if decision != Decision.APPROVED:
                return RefundResult(row["action_id"], decision, execution, reason)

        # This is the only path to submission. A crash here leaves a durable
        # claim; even a duplicate click with the original handle only reconciles.
        store._inject("after_intent")
        with store._transaction() as db:
            row = self._lookup(db, handle, request)
            if row["execution"] != Execution.CLAIMED:
                return self._result(db, row, request)
            action = row["action_id"]
            db.execute("SAVEPOINT refund_effect")
            try:
                if not row["issued"] <= _timestamp(store._clock()) < row["expires"]:
                    raise RefundDenied("expired")
                if row["invalidated"]:
                    raise RefundDenied("condition_invalidated")
                oid, receipt, checks = store._prepare(db, action, request)
                if row["preview_hash"] != _preview_hash(receipt, checks):
                    raise RefundDenied("preview_changed")
                store._write(db, oid, receipt)
            except RefundDenied as exc:
                db.execute("ROLLBACK TO refund_effect")
                result = RefundResult(action, decision, Execution.FAILED, str(exc))
            else:
                result = RefundResult(action, decision, Execution.SUCCEEDED, "succeeded", receipt)
            db.execute("RELEASE refund_effect")
            transition_execution(Execution.CLAIMED, result.execution_status)
            db.execute(
                "UPDATE refund_clicks SET execution=?,reason=? WHERE handle=?",
                (result.execution_status, result.reason, handle),
            )
        if result.receipt is not None:
            store._inject("after_commit")
        return result
