"""Opt-in, actor-bound filtering before a model reply can leave this Run.

Keep the scope in this coroutine only. Never pass protected facts to a model,
cache them across rounds, or put the matching string in a receipt.
"""

from __future__ import annotations

from dataclasses import replace

from sqlalchemy import select

from packages.model_gateway.contracts import ModelResponse
from packages.support.reply_scope_guard import REFUSAL, CustomerReplyGuardV2
from packages.support.reply_scope_runtime import resolve_reply_guard


async def read_scope(graph, provider) -> CustomerReplyGuardV2:
    from packages.threads.models import AgentThread

    run = graph.run
    if (
        str(run.workspace_id) != str(graph.context.workspace_id)
        or str(run.created_by) != str(graph.context.user_id)
        or getattr(graph.service, "reply_scope_provider", None) is not provider
    ):
        raise ValueError("Customer response scope unavailable")
    thread = None
    if run.thread_id is not None:
        async with graph.service.session_factory() as db:
            thread = await db.scalar(
                select(AgentThread).where(
                    AgentThread.id == run.thread_id,
                    AgentThread.workspace_id == run.workspace_id,
                    AgentThread.created_by == run.created_by,
                )
            )
        if thread is None:
            raise ValueError("Customer response scope unavailable")
    return await resolve_reply_guard(
        provider, graph.context, run, thread, getattr(graph.service, "reply_scope_case_id", None)
    )


def protect(
    before: CustomerReplyGuardV2, after: CustomerReplyGuardV2, response: ModelResponse
) -> tuple[ModelResponse, bool]:
    if before.policy.owner_customer_id != after.policy.owner_customer_id:
        raise ValueError("Customer binding changed")
    # Check both snapshots. A disappearing record does not declassify text already
    # observed. Tool arguments can otherwise leak via a transcript or approval.
    fragments = [response.content]
    for call in response.tool_calls:
        fragments.extend([call.name, call.arguments_json(), call.provider_tool_call_id or ""])
    if not any(g.match_content(piece) for g in (before, after) for piece in fragments if piece):
        return response, False
    # Do not turn a truncation or a provider refusal into a successful completion.
    reason = response.finish_reason
    return (
        replace(
            response,
            content=REFUSAL,
            tool_calls=(),
            finish_reason="stop" if reason == "tool_calls" else reason,
        ),
        True,
    )
