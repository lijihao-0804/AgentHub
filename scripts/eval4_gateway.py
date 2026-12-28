"""Local DEV only. All callers in a trial must share one ledger directory.

Each dispatch permanently occupies five fen, including cancelled or unknown
attempts. Historical uncached estimates are separate from this gross ceiling.
"""

import hashlib
import re
import sqlite3
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.configured_route import ConfiguredRoute, Endpoint, build_gateway
from packages.model_gateway.contracts import ModelMessage, ModelRequest, RetryPolicy
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayErrorCode

_HOST = re.compile(r"ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com")
_MODEL = "deepseek-v4.1-flash-1214"
_RESERVE_FEN = 5
_SHORT_FEN = 2
_LIMIT_FEN = 4250
_HARD_FEN = 5000


def _request_hash(request_id: str) -> str:
    if type(request_id) is not str or not request_id.strip():
        raise ValueError("Invalid request ID")
    return hashlib.sha256(request_id.encode()).hexdigest()


def _consistent_usage(usage) -> bool:
    """Check redundant provider evidence before committing a cost estimate."""
    inputs, outputs = usage.input_tokens, usage.output_tokens
    if type(inputs) is not int or type(outputs) is not int:
        return False
    total = getattr(usage, "total_tokens", inputs + outputs)
    cached = getattr(usage, "cached_tokens", None)
    return (
        type(total) is int
        and total == inputs + outputs
        and (cached is None or (type(cached) is int and 0 <= cached <= inputs))
    )


def _validate_limits(input_bytes: int, max_tokens: int, *, extended: bool = False) -> None:
    if type(input_bytes) is not int or not 1 <= input_bytes <= 6000:
        raise ValueError("Evaluation input must be 1..6000 UTF-8 bytes")
    # Even at the full 8192-token input context and 3072 output tokens, the
    # locked 2/8 CNY per million estimate is under the five-fen reservation.
    if (
        type(extended) is not bool
        or type(max_tokens) is not int
        or not 1 <= max_tokens <= (3072 if extended else 1024)
    ):
        raise ValueError("Invalid output limit")


class IncompleteAttempt(RuntimeError):
    """A dispatched request did not yield an admissible completion."""


class ShortStop(StrEnum):
    """Only closed codes may cross into the local diagnostic record."""

    OTHER = "other"
    RESERVATION = "reservation"
    CANCELLED = "cancelled"
    TIMEOUT = "stream_timeout"
    STREAM = "stream"
    NO_FINAL = "no_final"
    OUTPUT_LIMIT = "output_limit"
    BAD_FINISH = "bad_finish"
    MISSING_USAGE = "missing_usage"
    TOOL_CALL = "tool_call"
    EMPTY = "empty"
    MISMATCH = "delta_mismatch"
    USAGE_LIMIT = "usage_limit"
    SETTLEMENT = "settlement"


class EvaluationLedger:
    """Synchronous, single-event-loop worker ledger shared with EvaluationGateway.

    Use one context across dispatch and settlement. Only the reserving instance
    can settle its live calls. On cancellation, error or missing evidence, omit
    settlement. Closing the context never releases or adopts reservations.
    """

    def __init__(
        self,
        ledger_dir: Path,
        *,
        extended: bool = False,
        reservation_fen: int = _LIMIT_FEN,
        short_context: bool = False,
    ):
        # Only short non-thinking probes. At 8192 input + 160 output the
        # locked 2/8 per-million rate gives 0.017664 CNY before cache credits.
        self._unit = _SHORT_FEN if short_context else _RESERVE_FEN
        if (
            type(extended) is not bool
            or type(short_context) is not bool
            or (short_context and extended)
            or type(reservation_fen) is not int
            or not self._unit <= reservation_fen <= _HARD_FEN
            or reservation_fen % self._unit
        ):
            raise ValueError("Invalid evaluation limit")
        self._reservation_fen = reservation_fen
        self._extended = extended
        self._dir = ledger_dir
        self._db: sqlite3.Connection | None = None
        self._pending: dict[str, int] = {}

    def _open_local(self) -> sqlite3.Connection:
        return sqlite3.connect(self._dir / "eval4.sqlite3")

    def __enter__(self) -> "EvaluationLedger":
        if self._db is not None:
            raise RuntimeError("Ledger already open")
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = self._open_local()
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                f"""CREATE TABLE IF NOT EXISTS attempts (
                    request_hash TEXT PRIMARY KEY NOT NULL,
                    reserved_fen INTEGER NOT NULL CHECK(reserved_fen = {self._unit}),
                    status TEXT NOT NULL DEFAULT 'RESERVED_OR_UNKNOWN',
                    input_tokens INTEGER, output_tokens INTEGER, cost_cny TEXT
                )"""
            )
            if self._unit == _SHORT_FEN:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("""CREATE TABLE IF NOT EXISTS short_policy (
                     singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                     ceiling INTEGER NOT NULL, stopped INTEGER NOT NULL DEFAULT 0)""")
                    if not db.execute("SELECT 1 FROM short_policy").fetchone():
                        if db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone():
                            raise ValueError("Cannot adopt an existing ledger")
                        db.execute(
                            "INSERT INTO short_policy VALUES (1, ?, 0)", (self._reservation_fen,)
                        )
                    self._check_policy(db)
        except Exception:
            db.close()
            raise
        self._db = db
        return self

    def __exit__(self, exc_type, exc, tb):
        self._pending.clear()
        if self._db is not None:
            self._db.close()
            self._db = None

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("Ledger is closed")
        return self._db

    def occupied(self) -> int:
        """Number of permanently reserved calls, including outcomes still unknown."""
        return self._connection().execute("SELECT count(*) FROM attempts").fetchone()[0]

    def require_clean_start(self):
        """Never start a new short run behind an unconfirmed reservation."""
        db = self._connection()
        self._check_policy(db)
        if db.execute(
            "SELECT 1 FROM attempts WHERE status <> 'SETTLED_ESTIMATE' LIMIT 1"
        ).fetchone():
            raise ValueError("Unconfirmed model reservation requires reconciliation")

    def _check_policy(self, db):
        if db.execute("SELECT ceiling,stopped FROM short_policy").fetchall() != [
            (self._reservation_fen, 0)
        ]:
            raise ValueError("Short budget unavailable or changed")

    def stop_short(
        self,
        reason: ShortStop = ShortStop.OTHER,
        provider_code: ModelGatewayErrorCode | None = None,
    ):
        if self._unit == _SHORT_FEN:
            db = self._connection()
            with db:
                changed = db.execute(
                    "UPDATE short_policy SET stopped=1 WHERE singleton=1 AND stopped=0"
                ).rowcount
            # Commit the stop *before* optional diagnostics. A disk or schema
            # error in this second transaction must not reopen the budget.
            if changed != 1:
                return
            code = reason if type(reason) is ShortStop else ShortStop.OTHER
            provider = provider_code if type(provider_code) is ModelGatewayErrorCode else None
            try:
                with db:
                    db.execute("""CREATE TABLE IF NOT EXISTS short_stop (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        reason TEXT NOT NULL, gateway_code TEXT)""")
                    db.execute(
                        "INSERT INTO short_stop VALUES (1, ?, ?)",
                        (code.value, provider.value if provider is not None else None),
                    )
            except sqlite3.Error:
                # Do not mask the original failure or a caller's cancellation.
                return

    def _check_reservation(self, db: sqlite3.Connection, digest: str) -> None:
        """Only a block-aware subclass can authorize a manifested ledger."""
        if db.execute(
            "SELECT 1 FROM main.sqlite_master "
            "WHERE type='table' AND name='ctx_manifest' COLLATE NOCASE"
        ).fetchone():
            raise ValueError("Block ledger requires a verified reservation")

    def reserve(self, request_id: str, *, input_bytes: int, max_tokens: int) -> None:
        """Commit before one physical call. Count all admitted input including system."""
        db = self._connection()
        digest = _request_hash(request_id)
        _validate_limits(input_bytes, max_tokens, extended=self._extended)
        if self._unit == _SHORT_FEN and max_tokens > 160:
            raise ValueError("Short evaluation output exceeds 160 tokens")
        # No await inside this transaction. Network waits never hold a DB lock.
        with db:
            self._begin_reservation(db)
            if self._unit == _SHORT_FEN:
                self._check_policy(db)
            self._check_reservation(db, digest)
            count, fen = db.execute(
                "SELECT count(*), coalesce(sum(reserved_fen), 0) FROM attempts"
            ).fetchone()
            if fen != count * self._unit:
                raise ValueError("Do not mix reservation classes")
            if (
                count >= self._reservation_fen // self._unit
                or fen + self._unit > self._reservation_fen
            ):
                raise RuntimeError("Evaluation budget exhausted")
            try:
                db.execute(
                    "INSERT INTO attempts(request_hash, reserved_fen) VALUES (?, ?)",
                    (digest, self._unit),
                )
            except sqlite3.IntegrityError:
                raise ValueError("Duplicate evaluation request") from None
            self._bind_reservation(db, digest, max_tokens)
        self._pending[digest] = max_tokens

    def _begin_reservation(self, db):
        db.execute("BEGIN IMMEDIATE")

    def _bind_reservation(self, db, digest, max_tokens):
        """Do not silently drop the shared cap on a subsequent process start."""
        if db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE lower(name)='shared_short_binding'"
        ).fetchone():
            raise ValueError("Shared cost window required")

    def settle(self, request_id: str, *, input_tokens: int, output_tokens: int) -> str:
        """Record verified provider totals once and return estimated CNY at 2/8 per M.

        Never supply locally estimated counts. Invalid evidence or a failed
        write consumes the settlement opportunity and leaves the full reserve.
        """
        db = self._connection()
        digest = _request_hash(request_id)
        limit = self._pending.pop(digest, None)
        if limit is None:
            raise ValueError("No live reservation for this request")
        cost = self._usage_cost(input_tokens, output_tokens, limit)
        with db:
            self._settle_attempt(db, digest, input_tokens, output_tokens, cost)
        return cost

    def _usage_cost(self, input_tokens: int, output_tokens: int, limit: int) -> str:
        if (
            type(input_tokens) is not int
            or input_tokens <= 0
            or type(output_tokens) is not int
            or not 0 < output_tokens <= limit
        ):
            raise ValueError("Invalid provider token usage")
        micro_cny = 2 * input_tokens + 8 * output_tokens
        if micro_cny > self._unit * 10_000 or (self._unit == _SHORT_FEN and input_tokens > 8192):
            raise RuntimeError("Estimate exceeds reservation")
        cost = f"0.{micro_cny:06d}"
        return cost

    def _settle_attempt(self, db, digest, input_tokens, output_tokens, cost):
        """Caller owns the transaction. The same compare-and-set fences recovered usage."""
        updated = db.execute(
            """UPDATE attempts SET status='SETTLED_ESTIMATE', input_tokens=?,
               output_tokens=?, cost_cny=? WHERE request_hash=?
               AND status='RESERVED_OR_UNKNOWN' AND reserved_fen=?
               AND input_tokens IS NULL AND output_tokens IS NULL AND cost_cny IS NULL""",
            (input_tokens, output_tokens, cost, digest, self._unit),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Reservation changed before settlement")


class EvaluationGateway:
    def __init__(
        self,
        host: str,
        key: str,
        ledger_dir: Path,
        *,
        extended: bool = False,
        reservation_fen: int = _LIMIT_FEN,
        short_context: bool = False,
    ):
        if type(host) is not str or not _HOST.fullmatch(host):
            raise ValueError("Invalid Beijing workspace host")
        if (
            type(key) is not str
            or not key
            or not key.isascii()
            or not key.isprintable()
            or " " in key
        ):
            raise ValueError("Invalid provider credential")
        self._base = f"https://{host}/compatible-mode/v1"
        self._short_context = short_context
        self._key = key
        self._extended = extended
        self._ledger = EvaluationLedger(
            ledger_dir,
            extended=extended,
            reservation_fen=reservation_fen,
            short_context=short_context,
        )
        self._workspace = str(uuid4())
        self._adapter = NativeProviderAdapter(egress_policy=ProviderEgressPolicy())

    async def __aenter__(self):
        self._ledger.__enter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._ledger.__exit__(exc_type, exc, tb)

    async def ask(
        self,
        request_id: str,
        system: str,
        user: str,
        *,
        max_tokens: int = 512,
        thinking: bool = False,
    ) -> dict:
        if self._short_context:
            raise ValueError("Short context requires a bounded streamed request")
        digest = _request_hash(request_id)
        if type(thinking) is not bool:
            raise ValueError("Invalid generation options")
        if type(system) is not str or type(user) is not str or not user.strip():
            raise ValueError("Invalid input")
        input_bytes = len(system.encode()) + len(user.encode())
        _validate_limits(input_bytes, max_tokens, extended=self._extended)
        ctx = WorkspaceExecutionContext(
            workspace_id=self._workspace,
            organization=OrganizationContext(
                organization_id=self._workspace,
                org_role="member",
                principal=PrincipalContext(request_id=digest, trace_id=uuid4().hex),
            ),
            execution_origin="EVALUATION",
        )
        endpoint = Endpoint(
            name="eval4",
            provider="openai-compatible",
            model=_MODEL,
            base_url=self._base,
            api_key=self._key,
            max_tokens=max_tokens,
            timeout_seconds=Decimal("90"),
            capabilities={
                "gateway_adapter": "native",
                "reasoning_mode": "low" if thinking else "off",
                "reasoning_modes": ["off", "low"],
                "max_context_tokens": 8192,
                "max_output_tokens": max_tokens,
                "tool_calling": False,
                "structured_output": False,
                "streaming": False,
                "vision": False,
            },
        )
        gateway, profile_id = build_gateway(
            ConfiguredRoute(1, "local-rag", endpoint, ()), ctx, adapter=self._adapter
        )
        profiles = await gateway.resolver.resolve_chain(ctx, profile_id)
        messages = (ModelMessage("system", system), ModelMessage("user", user))
        admitted = ContextBudgetPolicy(
            profiles=profiles, config=ContextBudgetConfig(reserved_output_tokens=max_tokens)
        ).admit(
            messages, categories=(ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK)
        )
        if admitted.messages != messages:
            raise ValueError("Evaluation input changed during admission")
        request = ModelRequest(messages=admitted.messages, retry_policy=RetryPolicy(max_attempts=1))
        self._ledger.reserve(request_id, input_bytes=input_bytes, max_tokens=max_tokens)
        start = perf_counter_ns()
        try:
            response = await gateway.generate(ctx, profile_id, request)
        except Exception:
            # Never persist provider errors or propagate request/response bodies.
            raise IncompleteAttempt("Evaluation generation failed") from None
        latency = (perf_counter_ns() - start) // 1_000_000
        usage = response.usage
        if (
            usage is None
            or not _consistent_usage(usage)
            or usage.output_tokens > max_tokens
            or not response.content.strip()
            or response.tool_calls
            or response.finish_reason != "stop"
        ):
            raise IncompleteAttempt("Incomplete evaluation response")
        cost = self._ledger.settle(
            request_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens
        )
        return {
            "text": response.content,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "latency_ms": latency,
            "first_text_ms": None,
            "cost_cny": cost,
        }
