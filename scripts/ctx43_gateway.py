"""Opt-in Beijing evaluation transport. A single shared irreversible budget ledger."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import aclosing
from decimal import Decimal
from time import perf_counter_ns
from uuid import uuid4

from scripts.ctx43_budget import admit
from scripts.ctx43_cost import usage_row

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.configured_route import ConfiguredRoute, Endpoint, build_gateway
from packages.model_gateway.contracts import ModelMessage, ModelRequest, RetryPolicy
from scripts.eval4_gateway import EvaluationGateway, IncompleteAttempt

MODEL = "deepseek-v4.1-flash-1214"
_ACTION = re.compile(r'"action"\s*:\s*"(?:answer|unknown|write|check|deny)"')


def elapsed(start):
    return (perf_counter_ns() - start) / 1_000_000


class ContextTransport(EvaluationGateway):
    """No hidden retries. A partial/invalid stream keeps the whole reservation."""

    async def request(self, request_id, messages, *, window, reserve):
        messages, report = admit(messages, window=window, reserve=reserve)
        if window > 8192:
            raise ValueError("unsupported window")
        size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
        ctx = WorkspaceExecutionContext(
            workspace_id=self._workspace,
            organization=OrganizationContext(
                organization_id=self._workspace,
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
                structured_output=False,
                streaming=True,
                vision=False,
            ),
        )
        gateway, profile = build_gateway(
            ConfiguredRoute(1, "local-rag", ep, ()), ctx, adapter=self._adapter
        )
        request = ModelRequest(
            messages=tuple(ModelMessage(**msg) for msg in messages),
            retry_policy=RetryPolicy(max_attempts=1),
        )
        self._ledger.reserve(request_id, input_bytes=size, max_tokens=reserve)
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
                        response = event.response
        except Exception:
            raise IncompleteAttempt("context stream interrupted") from None
        duration = elapsed(start)
        if (
            response is None
            or response.usage is None
            or response.tool_calls
            or not text.strip()
            or text != response.content
            or response.finish_reason != "stop"
        ):
            raise IncompleteAttempt("no complete metered response")
        usage = response.usage
        self._ledger.settle(
            request_id, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens
        )
        return text, dict(
            **usage_row(
                estimated=report["estimated"],
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                first_ms=first,
                elapsed_ms=duration,
            ),
            first_text_ms=token,
        )
