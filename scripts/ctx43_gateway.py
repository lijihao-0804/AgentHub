"""Opt-in Beijing evaluation transport. A single shared irreversible budget ledger."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
from contextlib import aclosing
from decimal import Decimal
from time import perf_counter_ns
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.configured_route import ConfiguredRoute, Endpoint, build_gateway
from packages.model_gateway.contracts import ModelMessage, ModelRequest, RetryPolicy
from packages.model_gateway.errors import EmptyModelResponseError, ModelGatewayError
from scripts.ctx43_budget import admit
from scripts.ctx43_cost import usage_row
from scripts.ctx43_summary import (
    SummaryAdmissionError,
    SummaryHardFailure,
    summary_deadline_expired,
)
from scripts.eval4_gateway import EvaluationGateway, IncompleteAttempt, ShortStop, _consistent_usage

MODEL = "deepseek-v4.1-flash-1214"
_ACTION = re.compile(r'"action"\s*:\s*"(?:answer|unknown|write|check|deny)"')


def elapsed(start):
    return (perf_counter_ns() - start) / 1_000_000


class MeteringFailure(SummaryHardFailure, IncompleteAttempt):
    """A reservation, dispatch, or settlement has no safe continuation."""

    def __init__(self, message, reason=ShortStop.OTHER, gateway_code=None):
        super().__init__(message)
        self.reason = reason
        self.gateway_code = gateway_code


def _stop_reason(error):
    if isinstance(error, asyncio.CancelledError):
        return ShortStop.CANCELLED, None
    if isinstance(error, MeteringFailure):
        return error.reason, error.gateway_code
    return ShortStop.OTHER, None


def _incomplete(response, text):
    if response is None:
        return ShortStop.NO_FINAL
    if response.finish_reason != "stop":
        return (
            ShortStop.OUTPUT_LIMIT if response.finish_reason == "length" else ShortStop.BAD_FINISH
        )
    if response.usage is None:
        return ShortStop.MISSING_USAGE
    if response.tool_calls:
        return ShortStop.TOOL_CALL
    if not text.strip():
        return ShortStop.EMPTY
    if text != response.content:
        return ShortStop.MISMATCH
    return None


_blocked_ledgers = WeakValueDictionary()


def _authorize(check):
    try:
        decision = check()
        if inspect.iscoroutine(decision):
            decision.close()
    except Exception:
        raise PermissionError("context authorization denied") from None
    if decision is not True:
        raise PermissionError("context authorization denied")
    return True


def _dispatch(dispatch, request_id, authorize):
    """The ledger must recheck the live grant inside its dispatch transaction."""
    verified = False

    def recheck():
        nonlocal verified
        verified = False
        verified = _authorize(authorize)
        return True

    result = dispatch(request_id, authorize=recheck)
    if inspect.iscoroutine(result):
        result.close()
    if not verified or (result is not None and result is not True):
        raise PermissionError("context dispatch denied")


class ContextTransport(EvaluationGateway):
    """No hidden retries. A partial/invalid stream keeps the whole reservation."""

    def accept_metered_limits(self):
        """Opt in before dispatch. Incomplete text is never a tool proposal."""
        if not getattr(self, "_short_context", False) or getattr(self, "_started", False):
            raise ValueError("Expected an unused short evaluation transport")
        self._ledger.require_clean_start()
        self._zero_limits = True

    def bind_trial(self, workspace_id, organization_id, base_url):
        """Pin the operator's authorized, non-secret destination before dispatch."""
        if (
            getattr(self, "_trial", None) is not None
            or not all(
                type(x) is str and str(UUID(x)) == x for x in (workspace_id, organization_id)
            )
            or type(base_url) is not str
            or not base_url.startswith("https://")
            or base_url != self._base
        ):
            raise PermissionError("Invalid trial binding")
        self._workspace = workspace_id
        self._organization = organization_id
        self._trial = (workspace_id, organization_id, base_url, MODEL)

    def verify_trial(self, workspace_id):
        pinned = getattr(self, "_trial", None)
        if (
            not pinned
            or type(workspace_id) is not str
            or workspace_id != self._workspace
            or pinned != (self._workspace, self._organization, self._base, MODEL)
        ):
            raise PermissionError("Foreign trial binding")
        return True

    async def request(
        self, request_id, messages, *, window, reserve, strict_decision=False, authorize=None
    ):
        """An optional synchronous final gate must return exactly True."""
        if getattr(self, "_blocked", False) or id(self._ledger) in _blocked_ledgers:
            raise MeteringFailure("context ledger blocked")
        if window > 8192:
            raise ValueError("unsupported window")
        try:
            messages, report = admit(messages, window=window, reserve=reserve)
        except ValueError as exc:
            raise SummaryAdmissionError("context admission failed") from exc
        size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
        if type(strict_decision) is not bool:
            raise ValueError("Invalid output contract")
        schema = None
        if strict_decision:
            from scripts.ctx45_format import decision_schema, schema_bytes

            schema = decision_schema()
            overhead = schema_bytes(schema)
            size += overhead
            admit(messages, window=window, reserve=reserve + overhead)
        ctx = WorkspaceExecutionContext(
            workspace_id=self._workspace,
            organization=OrganizationContext(
                organization_id=getattr(self, "_organization", self._workspace),
                org_role="member",
                principal=PrincipalContext(
                    request_id=hashlib.sha256(request_id.encode()).hexdigest(), trace_id=uuid4().hex
                ),
            ),
            execution_origin="EVALUATION",
        )
        ep = Endpoint(
            name="ctx43",
            provider="openai-compatible",
            model=MODEL,
            base_url=self._base,
            temperature=Decimal("0"),
            api_key=self._key,
            max_tokens=reserve,
            timeout_seconds=Decimal("45"),
            capabilities=dict(
                gateway_adapter="native",
                reasoning_mode="off",
                reasoning_modes=["off", "low"],
                max_context_tokens=window,
                max_output_tokens=reserve,
                tool_calling=False,
                structured_output=strict_decision,
                streaming=True,
                vision=False,
            ),
        )
        gateway, profile = build_gateway(
            ConfiguredRoute(1, "local-rag", ep, ()), ctx, adapter=self._adapter
        )
        request = ModelRequest(
            messages=tuple(ModelMessage(**msg) for msg in messages),
            response_schema=schema,
            retry_policy=RetryPolicy(max_attempts=1),
        )
        # No suspension before _metered's first operation (irreversible reserve).
        # A denial here has no accounting effect. Errors inside reserve still
        # block the ledger, including PermissionError raised by the ledger.
        if getattr(self, "_trial", None) is not None:
            self.verify_trial(self._workspace)
            if strict_decision or window != 1536 or reserve != 160:
                raise PermissionError("Trial configuration changed")
        block = hasattr(self._ledger, "dispatch")
        if authorize is not None:
            _authorize(authorize)
        elif block:
            raise PermissionError("context authorization denied")
        self._started = True
        try:
            return await self._metered(
                request_id,
                size,
                reserve,
                window,
                gateway,
                ctx,
                profile,
                request,
                report,
                **({"authorize": authorize} if block else {}),
            )
        except (Exception, asyncio.CancelledError) as error:
            # Keep the original reservation. A later call must not spend the
            # balance, even if an outer evaluation loop catches the exception.
            self._blocked = True
            try:
                _blocked_ledgers[id(self._ledger)] = self._ledger
            except TypeError:
                # Some slotted test doubles do not support weak references.
                pass
            if getattr(self, "_short_context", False):
                self._ledger.stop_short(*_stop_reason(error))
            if isinstance(error, asyncio.CancelledError):
                if not summary_deadline_expired():
                    raise
            elif isinstance(error, MeteringFailure):
                raise
            raise MeteringFailure("context metering incomplete") from None

    async def _metered(
        self,
        request_id,
        size,
        reserve,
        window,
        gateway,
        ctx,
        profile,
        request,
        report,
        *,
        authorize=None,
    ):
        try:
            reserved = self._ledger.reserve(request_id, input_bytes=size, max_tokens=reserve)
            if inspect.iscoroutine(reserved):
                reserved.close()
            if reserved is False or inspect.isawaitable(reserved):
                raise ValueError("reservation denied")
            if authorize is not None or hasattr(self._ledger, "dispatch"):
                if authorize is None:
                    raise PermissionError("context authorization denied")
                _dispatch(self._ledger.dispatch, request_id, authorize)
        except Exception:
            raise MeteringFailure("context reservation denied", ShortStop.RESERVATION) from None
        start = perf_counter_ns()
        text = ""
        first = token = None
        response = None
        try:
            async with aclosing(gateway.stream(ctx, profile, request)) as stream:
                async for event in stream:
                    if event.message_delta:
                        text += event.message_delta
                        if token is None and text.strip():
                            token = elapsed(start)
                        if first is None and _ACTION.search(text):
                            first = elapsed(start)
                    if event.response:
                        if response is not None:
                            raise MeteringFailure("multiple terminal records", ShortStop.MISMATCH)
                        response = event.response
        except EmptyModelResponseError as exc:
            reason = ShortStop.OUTPUT_LIMIT if exc.output_limit_reached else ShortStop.EMPTY
            raise MeteringFailure("no complete metered response", reason, exc.code) from None
        except ModelGatewayError as exc:
            raise MeteringFailure(
                "context stream interrupted", ShortStop.STREAM, exc.code
            ) from None
        except TimeoutError:
            raise MeteringFailure("context stream interrupted", ShortStop.TIMEOUT) from None
        except MeteringFailure:
            raise
        except Exception:
            raise MeteringFailure("context stream interrupted", ShortStop.STREAM) from None
        duration = elapsed(start)
        reason = _incomplete(response, text)
        limited = (
            reason is ShortStop.OUTPUT_LIMIT
            and getattr(self, "_zero_limits", False) is True
            and getattr(self, "_short_context", False) is True
            and response is not None
            and response.usage is not None
            and not response.tool_calls
            and bool(text.strip())
            and text == response.content
        )
        if reason is not None and not limited:
            raise MeteringFailure("no complete metered response", reason)
        usage = response.usage
        if not _consistent_usage(usage) or (
            getattr(self, "_zero_limits", False)
            and not (
                0 < usage.input_tokens <= window - reserve and 0 < usage.output_tokens <= reserve
            )
        ):
            raise MeteringFailure("invalid bounded model usage", ShortStop.USAGE_LIMIT)
        if usage.output_tokens > reserve or usage.input_tokens + usage.output_tokens > window:
            raise MeteringFailure("context usage exceeds limit", ShortStop.USAGE_LIMIT)
        try:
            settled = self._ledger.settle(
                request_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens
            )
        except Exception:
            raise MeteringFailure("context settlement denied", ShortStop.SETTLEMENT) from None
        if inspect.iscoroutine(settled):
            settled.close()
        if settled is False or inspect.isawaitable(settled):
            raise MeteringFailure("context settlement denied", ShortStop.SETTLEMENT)
        return ("" if limited else text), dict(
            **usage_row(
                estimated=report["estimated"],
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=getattr(usage, "cached_tokens", None),
                first_ms=first,
                elapsed_ms=duration,
            ),
            first_text_ms=token,
            **({"limited": True} if limited else {}),
        )
