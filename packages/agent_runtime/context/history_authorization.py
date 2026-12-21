"""Checks on the exact sources and messages of one model request."""

from __future__ import annotations

import json

from sqlalchemy import select

from packages.agent_runtime.context.history_runtime import thread_turn_messages
from packages.agent_runtime.context_budget import render_memory_content
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from packages.threads.models import AgentThread, ThreadTurn


def _invalid():
    return AgentHubError(
        "AGENT_HISTORY_SNAPSHOT_INVALID", "History does not match its source.", 422
    )


async def require_owned_sources(factory, run, run_ids):
    """The current and earlier turns must belong to the same owner and agent.

    An agent may publish a newer version between turns. Compare the agent,
    not the two version IDs. Check the bidirectional Turn link and watermark.
    """
    ids = set(run_ids)
    if run.id in ids:
        raise _invalid()
    async with factory() as session:
        rows = await session.execute(
            select(AgentRun.id, ThreadTurn.sequence)
            .select_from(AgentRun)
            .join(ThreadTurn, ThreadTurn.id == AgentRun.thread_turn_id)
            .join(AgentThread, AgentThread.id == ThreadTurn.thread_id)
            .join(AgentVersion, AgentVersion.id == AgentRun.agent_version_id)
            .where(
                AgentRun.id.in_(ids | {run.id}),
                AgentRun.workspace_id == run.workspace_id,
                AgentRun.created_by == run.created_by,
                AgentRun.thread_id == run.thread_id,
                AgentThread.workspace_id == run.workspace_id,
                AgentThread.id == run.thread_id,
                AgentThread.created_by == run.created_by,
                AgentVersion.workspace_id == run.workspace_id,
                AgentVersion.agent_id == AgentThread.agent_id,
                ThreadTurn.workspace_id == run.workspace_id,
                ThreadTurn.agent_run_id == AgentRun.id,
                ThreadTurn.user_input == AgentRun.input_text,
                ThreadTurn.legacy_recovery_required.is_(False),
                (
                    (AgentRun.id == run.id)
                    & (AgentRun.agent_version_id == run.agent_version_id)
                    & (ThreadTurn.id == run.thread_turn_id)
                )
                | ((AgentRun.id != run.id) & (AgentRun.status == "SUCCEEDED")),
            )
        )
        positions = {key: seq for key, seq in rows}
    watermark = positions.pop(run.id, None)
    if (
        watermark is None
        or positions.keys() != ids
        or any(seq >= watermark for seq in positions.values())
    ):
        raise AgentHubError("FORBIDDEN", "Thread history is not authorized.", 403)
    return positions


def verify_search_positions(messages, tool_name, positions):
    """Never rerun a query to guess the source of an old search response."""
    for message in messages:
        if message.role != "tool" or message.name != tool_name:
            continue
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            if payload.get("status") == "ERROR" and "data" not in payload:
                continue
            data = payload.get("data")
            if isinstance(data, dict) and isinstance(data.get("turns"), list):
                hits = data["turns"]
                if (
                    set(data) <= {"turns", "query", "match_count"}
                    and data.get("match_count") == len(hits)
                    and all(
                        isinstance(hit, dict)
                        and type(hit.get("sequence")) is int
                        and hit["sequence"] in positions
                        and hit.get("turn_index", hit["sequence"]) == hit["sequence"]
                        for hit in hits
                    )
                ):
                    continue
            elif positions:
                # Admission may have reduced the response to an opaque preview.
                # Its complete source set was checked before accepting it.
                continue
        raise AgentHubError("FORBIDDEN", "Thread search has no source binding.", 403)


def verify_frozen_messages(state, history):
    """Deterministic plans cannot drop an exchange without a verified summary."""
    sources = history.source_manifest.selected_sources
    if len(sources) != len(history.turns):
        raise _invalid()
    expected, identities = [], []
    for source, turn in zip(sources, history.turns, strict=True):
        if (source.run_id, source.turn_id, source.sequence) != (
            turn.run_id,
            turn.turn_id,
            turn.sequence,
        ):
            raise _invalid()
        messages = thread_turn_messages(turn)
        expected.extend(messages)
        identities.extend([source.source_id] * len(messages))
    count = state.get("history_message_count", 0)
    actual = state["messages"][2 : 2 + count]
    if (
        count != len(expected)
        or list(state.get("history_exchange_ids", ())) != identities
        or list(actual) != expected
        # Python equality alone treats true and 1 as the same argument.
        or [c.arguments_json() for m in actual for c in m.tool_calls]
        != [c.arguments_json() for m in expected for c in m.tool_calls]
    ):
        raise _invalid()


def verify_legacy_messages(state, messages, source_ids):
    """Budget eviction may remove whole pairs, never substitute another source."""
    count = state["history_message_count"]
    actual = state["messages"][2 : 2 + count]
    if count % 2 or len(actual) != count or len(messages) != 2 * len(source_ids):
        raise _invalid()
    # Older checkpoints did not retain IDs. Require an ordered match against
    # the currently authorized window; a missing pair cannot be reconstructed.
    original = state.get("legacy_history_run_ids", source_ids)
    positions = {key: index for index, key in enumerate(original)}
    last = -1
    matched = []
    for index, key in enumerate(source_ids):
        offset = 2 * len(matched)
        if offset == count:
            break
        if positions.get(key, -1) > last and (
            messages[2 * index : 2 * index + 2] == actual[offset : offset + 2]
        ):
            matched.append(key)
            last = positions[key]
    if 2 * len(matched) != count:
        raise _invalid()
    return matched


def verify_memory_message(actual, frozen):
    """Legacy admission may omit a note or whole entries, but cannot rewrite them."""
    try:
        source = json.loads(frozen.content)
        visible = json.loads(actual.content)
        entries = visible["memories"]
        candidates = iter(source["memories"])
        if (
            not isinstance(entries, list)
            or (not entries and visible.get("truncated") is not True)
            or any(entry not in candidates for entry in entries)
        ):
            raise ValueError
        text = render_memory_content(
            entries,
            note=source.get("note") if "note" in visible else None,
            truncated=visible.get("truncated", False),
        )
        if actual != ModelMessage("system", text):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise AgentHubError(
            "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR", "Memory projection changed.", 422
        ) from None
