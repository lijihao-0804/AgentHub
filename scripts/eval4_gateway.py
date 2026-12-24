"""Local DEV only. All callers in a trial must share one ledger directory.

Each dispatch permanently occupies five fen, including cancelled or unknown
attempts. Historical uncached estimates are separate from this gross ceiling.
"""

import hashlib
import re
import sqlite3
from decimal import Decimal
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

_HOST = re.compile(r"ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com")
_MODEL = "deepseek-v4.1-flash-1214"
_MAX_CALLS = 850
_RESERVE_FEN = 5
_LIMIT_FEN = 4250


class EvaluationGateway:
    def __init__(self, host: str, key: str, ledger_dir: Path):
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
        self._key = key
        self._dir = ledger_dir
        self._db: sqlite3.Connection | None = None
        self._workspace = str(uuid4())
        self._adapter = NativeProviderAdapter(egress_policy=ProviderEgressPolicy())

    async def __aenter__(self):
        if self._db is not None:
            raise RuntimeError("Gateway already open")
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self._dir / "eval4.sqlite3")
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS attempts (
                    request_hash TEXT PRIMARY KEY NOT NULL,
                    reserved_fen INTEGER NOT NULL CHECK(reserved_fen = 5),
                    status TEXT NOT NULL DEFAULT 'RESERVED_OR_UNKNOWN',
                    input_tokens INTEGER, output_tokens INTEGER, cost_cny TEXT
                )"""
            )
        except Exception:
            db.close()
            raise
        self._db = db
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._db is not None:
            self._db.close()
            self._db = None

    @staticmethod
    def _reserve(db: sqlite3.Connection, digest: str) -> None:
        # No await inside this transaction. Network waits never hold a DB lock.
        with db:
            db.execute("BEGIN IMMEDIATE")
            count, fen = db.execute(
                "SELECT count(*), coalesce(sum(reserved_fen), 0) FROM attempts"
            ).fetchone()
            if count >= _MAX_CALLS or fen + _RESERVE_FEN > _LIMIT_FEN:
                raise RuntimeError("Evaluation budget exhausted")
            try:
                db.execute(
                    "INSERT INTO attempts(request_hash, reserved_fen) VALUES (?, ?)",
                    (digest, _RESERVE_FEN),
                )
            except sqlite3.IntegrityError:
                raise ValueError("Duplicate evaluation request") from None

    async def ask(
        self,
        request_id: str,
        system: str,
        user: str,
        *,
        max_tokens: int = 512,
        thinking: bool = False,
    ) -> dict:
        db = self._db
        if db is None:
            raise RuntimeError("Gateway is closed")
        if type(request_id) is not str or not request_id.strip():
            raise ValueError("Invalid request ID")
        if type(max_tokens) is not int or not 1 <= max_tokens <= 1024 or type(thinking) is not bool:
            raise ValueError("Invalid generation options")
        if type(system) is not str or type(user) is not str or not user.strip():
            raise ValueError("Invalid input")
        if len(system.encode()) + len(user.encode()) > 6000:
            raise ValueError("Evaluation input exceeds 6000 UTF-8 bytes")
        digest = hashlib.sha256(request_id.encode()).hexdigest()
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
        self._reserve(db, digest)
        start = perf_counter_ns()
        try:
            response = await gateway.generate(ctx, profile_id, request)
        except Exception:
            # Never persist provider errors or propagate request/response bodies.
            raise RuntimeError("Evaluation generation failed") from None
        latency = (perf_counter_ns() - start) // 1_000_000
        usage = response.usage
        if (
            usage is None
            or usage.output_tokens > max_tokens
            or not response.content.strip()
            or response.tool_calls
            or response.finish_reason not in (None, "stop")
        ):
            raise RuntimeError("Incomplete evaluation response")
        cost = Decimal(2 * usage.input_tokens + 8 * usage.output_tokens).scaleb(-6)
        if cost > Decimal("0.05"):
            raise RuntimeError("Estimate exceeds reservation")
        with db:
            db.execute(
                """UPDATE attempts SET status='SETTLED_ESTIMATE', input_tokens=?,
                   output_tokens=?, cost_cny=? WHERE request_hash=?""",
                (usage.input_tokens, usage.output_tokens, str(cost), digest),
            )
        return {
            "text": response.content,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "latency_ms": latency,
            "first_text_ms": None,
            "cost_cny": str(cost),
        }
