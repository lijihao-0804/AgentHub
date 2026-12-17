"""A separate durable CNY limit for one isolated E3 paid experiment."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from benchmarks.experiments.bailian_protocol import BAILIAN_MODEL
from packages.model_gateway.adapters.litellm.adapter import (
    LiteLLMProviderAdapter,
    openai_compatible_model_input,
)
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, CostEstimate
from packages.model_gateway.run_budget_adapter import (
    AttemptCostUpperBound,
    ModelAttemptBudgetError,
    ModelAttemptBudgetReservation,
    ModelAttemptKind,
)

_MICRO = 1_000_000
_RATE_BASIS = "bailian-beijing-1214-peak-20261217-2-8-cny"


def _refusal(message):
    return ModelAttemptBudgetError("E3_EXPERIMENT_BUDGET", message)


class E3ModelBudget:
    """Compose the same gateway adapter and cap across all arms and worker invocations."""

    def __init__(self, path: Path, *, experiment_id: str, limit_cny: Decimal = Decimal("30")):
        if not limit_cny.is_finite() or not 0 < limit_cny <= 30:
            raise ValueError("E3 requires a positive experiment cap of at most 30 CNY.")
        self.path = path
        self.ceiling = int(limit_cny * _MICRO)
        self.active: ContextVar[ModelAttemptBudgetReservation | None] = ContextVar(
            "e3_paid_attempt", default=None
        )
        with self._transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS budget (id TEXT PRIMARY KEY, cap INTEGER)")
            conn.execute("""CREATE TABLE IF NOT EXISTS attempt (
                id TEXT PRIMARY KEY, held INTEGER NOT NULL, actual INTEGER, status TEXT NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, response_id TEXT
            )""")
            row = conn.execute("SELECT id, cap FROM budget").fetchone()
            if row is None:
                conn.execute("INSERT INTO budget VALUES (?, ?)", (experiment_id, self.ceiling))
            elif row != (experiment_id, self.ceiling):
                raise ValueError("The existing E3 budget belongs to another experiment or cap.")
            conn.execute("UPDATE attempt SET status='UNKNOWN' WHERE status='RESERVED'")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def for_run(self, run, model_round: int):
        return _BoundAttempt(self, run.workspace_id, run.id, model_round)

    def summary(self):
        with self._transaction() as conn:
            rows = conn.execute("""SELECT status, COUNT(*), SUM(COALESCE(actual, held)),
                SUM(input_tokens), SUM(output_tokens) FROM attempt GROUP BY status""").fetchall()
        return {
            "pricing_basis": _RATE_BASIS,
            "cap_cny": str(Decimal(self.ceiling) / _MICRO),
            "occupied_cny": str(sum((Decimal(row[2]) for row in rows), Decimal(0)) / _MICRO),
            "by_state": {
                state: {
                    "requests": count,
                    "occupied_cny": str(Decimal(amount) / _MICRO),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                }
                for state, count, amount, input_tokens, output_tokens in rows
            },
        }

    def _hold(self, key: str, upper: int):
        with self._transaction() as conn:
            if conn.execute("SELECT id FROM attempt WHERE id = ?", (key,)).fetchone():
                raise _refusal("This exact model attempt already has a financial record.")
            actual, violations = conn.execute("""SELECT
                COALESCE(SUM(COALESCE(actual, held)), 0),
                COUNT(*) FILTER (WHERE status = 'BOUND_VIOLATION')
                FROM attempt""").fetchone()
            if violations or actual + upper > self.ceiling:
                raise _refusal("E3 has insufficient budget or a prior reservation overrun.")
            conn.execute(
                "INSERT INTO attempt (id,held,status) VALUES (?,?,'RESERVED')", (key, upper)
            )

    def _settle(self, key: str, input_tokens: int, output_tokens: int, response_id: str | None):
        actual = input_tokens * 2 + output_tokens * 8
        with self._transaction() as conn:
            held, status = conn.execute(
                "SELECT held,status FROM attempt WHERE id = ?", (key,)
            ).fetchone()
            if status != "RESERVED":
                raise _refusal("The E3 model attempt is not in a settleable state.")
            valid = actual <= held
            conn.execute(
                """UPDATE attempt SET actual=?, status=?, input_tokens=?, output_tokens=?,
                response_id=? WHERE id=?""",
                (
                    actual,
                    "SETTLED" if valid else "BOUND_VIOLATION",
                    input_tokens,
                    output_tokens,
                    response_id,
                    key,
                ),
            )
        if not valid:
            raise _refusal("Bailian usage exceeded the E3 reserved input or output envelope.")
        return Decimal(actual) / _MICRO


class _BoundAttempt:
    def __init__(self, budget, workspace_id: UUID, run_id: UUID, model_round: int):
        self.budget, self.workspace_id, self.run_id = budget, workspace_id, run_id
        self.call_identity = f"round-{model_round}"

    def is_bound_to_run(self, workspace_id, run_id, call_identity):
        return (workspace_id, run_id, call_identity) == (
            self.workspace_id,
            self.run_id,
            self.call_identity,
        )

    async def reserve_attempt(
        self,
        context,
        profile,
        request,
        *,
        provider,
        operation,
        profile_index,
        attempt_index,
        attempt_kind,
    ):
        if (
            UUID(context.workspace_id) != self.workspace_id
            or provider != "openai-compatible"
            or profile.model != BAILIAN_MODEL
            or profile.temperature != 0
            or operation != "generate"
            or profile_index != 0
            or attempt_index != 0
            or attempt_kind is not ModelAttemptKind.MAIN_MODEL
            or not 0 < profile.max_tokens <= 2048
        ):
            raise _refusal("Use the frozen E3 Bailian route with one non-streaming attempt.")
        request_bytes = len(json.dumps(openai_compatible_model_input(request), ensure_ascii=True))
        upper = (request_bytes + 2048) * 2 + profile.max_tokens * 8
        key = f"{self.run_id}/{self.call_identity}"
        self.budget._hold(key, upper)
        reservation = ModelAttemptBudgetReservation(
            self.workspace_id,
            self.run_id,
            key,
            attempt_kind,
            AttemptCostUpperBound(Decimal(upper) / _MICRO, "CNY", _RATE_BASIS),
        )
        self.budget.active.set(reservation)
        return reservation

    async def mark_unknown_outcome(self, reservation):
        with self.budget._transaction() as conn:
            conn.execute(
                "UPDATE attempt SET status='UNKNOWN' WHERE id=? AND status='RESERVED'",
                (reservation.attempt_identity,),
            )


class BudgetedE3BailianAdapter(LiteLLMProviderAdapter):
    """Dispatch only after a Run-bound reservation has been persisted by the gateway."""

    def __init__(self, budget: E3ModelBudget, client=None, *, reply_guard=None):
        super().__init__(client)
        self.budget = budget
        self.reply_guard = reply_guard

    async def complete(self, profile, credential, request):
        reservation = self.budget.active.get()
        if reservation is None:
            raise _refusal("E3 model dispatch lacks a Run-bound reservation.")
        self.budget.active.set(None)
        response = await super().complete(
            profile,
            credential,
            replace(request, request_mode=AliyunDeepSeekRequestMode.NON_THINKING),
        )
        if response.usage is None:
            raise _refusal("Bailian did not return usage for an E3 request.")
        estimate = self.budget._settle(
            reservation.attempt_identity,
            response.usage.input_tokens,
            response.usage.output_tokens,
            response.provider_response_id,
        )
        settled = replace(response, cost_estimate=CostEstimate(estimate, "CNY"))
        return self.reply_guard(settled) if self.reply_guard else settled
