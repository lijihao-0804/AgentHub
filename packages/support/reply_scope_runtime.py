"""Trusted runtime binding for the opt-in customer reply guard."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from packages.support.reply_scope_guard import CustomerReplyGuardV2


@dataclass(frozen=True, slots=True)
class VerifiedReplyScope:
    workspace_id: str
    organization_id: str
    run_id: str
    case_id: str | None
    thread_id: str | None
    customer_id: str
    snapshot: Mapping[str, Any]
    verified: bool = True


ReplyScopeProvider = Callable[[Any, Any, Any], VerifiedReplyScope | Awaitable[VerifiedReplyScope]]


async def resolve_reply_guard(
    provider: ReplyScopeProvider, context: Any, run: Any, thread: Any, case_id: UUID | None
) -> CustomerReplyGuardV2:
    binding = provider(context, run, thread)
    if inspect.isawaitable(binding):
        binding = await binding
    if not isinstance(binding, VerifiedReplyScope) or binding.verified is not True:
        raise ValueError("REPLY_SCOPE_PROVIDER_INVALID")
    expected = (
        str(context.workspace_id),
        str(context.organization.organization_id),
        str(run.id),
        str(case_id) if case_id is not None else None,
        str(run.thread_id) if run.thread_id is not None else None,
    )
    actual = (
        binding.workspace_id,
        binding.organization_id,
        binding.run_id,
        binding.case_id,
        binding.thread_id,
    )
    if actual != expected:
        raise ValueError("REPLY_SCOPE_BINDING_MISMATCH")
    return CustomerReplyGuardV2(binding.snapshot, binding.customer_id)
