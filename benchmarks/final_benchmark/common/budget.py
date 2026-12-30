"""Reusable atomic SQLite budget ledger for reproducible benchmark runs.

Enforces `BEGIN IMMEDIATE` reservation, idempotent settlement, stale-ACTIVE recovery,
and hard ceiling / unknown-count gates without storing secrets or absolute user paths.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class BudgetExceededError(RuntimeError):
    pass


class UnknownAllowanceExceededError(RuntimeError):
    pass


class DuplicateRequestError(RuntimeError):
    pass


@dataclass
class ReserveToken:
    req_id: str
    experiment: str
    reserved_cny: float
    active: bool = True


def compute_cost_cny(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    input_per_m: float = 2.0,
    output_per_m: float = 8.0,
) -> float:
    return round(
        (max(0, int(prompt_tokens)) * input_per_m + max(0, int(completion_tokens)) * output_per_m)
        / 1_000_000.0,
        8,
    )


class BenchmarkBudget:
    def __init__(
        self,
        db_path: Path,
        *,
        ceiling_cny: float = 50.0,
        unknown_stop: int = 500,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ceiling_cny = float(ceiling_cny)
        self.unknown_stop = int(unknown_stop)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger (
                    req_id TEXT PRIMARY KEY,
                    experiment TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reserved_cny REAL NOT NULL,
                    actual_cny REAL NOT NULL DEFAULT 0.0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    error_note TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
        finally:
            conn.close()

    def reserve(
        self,
        req_id: str,
        experiment: str,
        *,
        max_input_tokens: int = 4096,
        max_output_tokens: int = 512,
    ) -> ReserveToken:
        reserve_cny = compute_cost_cny(max_input_tokens, max_output_tokens)
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT status FROM ledger WHERE req_id = ?", (req_id,)
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                raise DuplicateRequestError(f"Duplicate req_id={req_id} ({existing[0]})")
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status='SETTLED' THEN actual_cny ELSE 0.0 END), 0.0),
                    COALESCE(
                        SUM(CASE WHEN status IN ('ACTIVE','UNKNOWN')
                            THEN reserved_cny ELSE 0.0 END),
                        0.0
                    ),
                    COALESCE(SUM(CASE WHEN status='UNKNOWN' THEN 1 ELSE 0 END), 0)
                FROM ledger
                """
            ).fetchone()
            spent, pending, unk = float(row[0]), float(row[1]), int(row[2])
            if unk >= self.unknown_stop:
                conn.execute("ROLLBACK")
                raise UnknownAllowanceExceededError(f"Unknown count {unk} >= {self.unknown_stop}")
            if spent + pending + reserve_cny > self.ceiling_cny + 1e-9:
                conn.execute("ROLLBACK")
                raise BudgetExceededError(
                    f"Exposure {spent + pending + reserve_cny:.6f} > {self.ceiling_cny:.2f}"
                )
            conn.execute(
                "INSERT INTO ledger "
                "(req_id, experiment, status, reserved_cny, created_at, updated_at) "
                "VALUES (?, ?, 'ACTIVE', ?, ?, ?)",
                (req_id, experiment, reserve_cny, now, now),
            )
            conn.execute("COMMIT")
            return ReserveToken(req_id=req_id, experiment=experiment, reserved_cny=reserve_cny)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def settle(self, token: ReserveToken, prompt_tokens: int, completion_tokens: int) -> float:
        if not token.active:
            return 0.0
        if prompt_tokens < 0 or completion_tokens < 0:
            self.mark_unknown(token, "negative_usage")
            return 0.0
        actual = compute_cost_cny(prompt_tokens, completion_tokens)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status FROM ledger WHERE req_id = ?", (token.req_id,)
            ).fetchone()
            if row is None or row[0] != "ACTIVE":
                conn.execute("ROLLBACK")
                token.active = False
                return 0.0
            conn.execute(
                "UPDATE ledger SET status='SETTLED', actual_cny=?, prompt_tokens=?, "
                "completion_tokens=?, updated_at=? WHERE req_id=?",
                (actual, int(prompt_tokens), int(completion_tokens), time.time(), token.req_id),
            )
            conn.execute("COMMIT")
            token.active = False
            return actual
        finally:
            conn.close()

    def mark_unknown(self, token: ReserveToken, note: str = "") -> None:
        if not token.active:
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE ledger SET status='UNKNOWN', error_note=?, updated_at=? "
                "WHERE req_id=? AND status='ACTIVE'",
                (note[:200], time.time(), token.req_id),
            )
            conn.execute("COMMIT")
            token.active = False
        finally:
            conn.close()

    def summary(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status='SETTLED' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status='SETTLED' THEN actual_cny ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='UNKNOWN' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status='UNKNOWN' THEN reserved_cny ELSE 0.0 END), 0.0)
                FROM ledger
                """
            ).fetchone()
        finally:
            conn.close()
        exposure = round(float(row[1]) + float(row[3]), 6)
        return {
            "metered_count": int(row[0]),
            "metered_cny": round(float(row[1]), 6),
            "unknown_count": int(row[2]),
            "unknown_bound_cny": round(float(row[3]), 6),
            "conservative_exposure_cny": exposure,
            "remaining_cny": round(self.ceiling_cny - exposure, 6),
        }
