"""Recover the earlier exchanges quoted by a persisted thread-search result."""

from __future__ import annotations

import json
from collections.abc import Mapping

from packages.agent_runtime.context.history_authorization import require_owned_sources
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH
from packages.agent_runtime.tool_offload import READ_ARTIFACT
from packages.agent_runtime.work_layer import HISTORY_SOURCE_MAX_TURNS
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError


def _denied():
    return AgentHubError("FORBIDDEN", "Historical search sources are unavailable.", 403)


def _references(turn):
    """Positions alone are insufficient. Compare both excerpts with the source."""
    for message in turn.messages:
        for call in message.tool_calls:
            if call.name == READ_ARTIFACT and str(
                call.arguments.get("artifact_ref", "")
            ).strip().startswith("history-"):
                # A persisted slice carries no independent proof of the original
                # artifact bytes. The current Run can still read it via its manifest.
                raise _denied()
        if message.role != "tool" or message.name != THREAD_HISTORY_SEARCH:
            continue
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            raise _denied() from None
        if not isinstance(payload, dict):
            raise _denied()
        if payload.get("status") == "ERROR" and "data" not in payload:
            continue
        data = payload.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("turns"), list)
            or data.get("match_count") != len(data["turns"])
            or set(data) - {"query", "match_count", "turns"}
        ):
            raise _denied()
        for hit in data["turns"]:
            if not isinstance(hit, Mapping):
                raise _denied()
            position = hit.get("sequence")
            if (
                type(position) is not int
                or type(turn.sequence) is not int
                or not 0 < position < turn.sequence
                or hit.get("turn_index", position) != position
                or set(hit)
                - {
                    "user_input",
                    "final_output",
                    "matched_terms",
                    "turn_index",
                    "tool_results",
                    "sequence",
                }
            ):
                raise _denied()
            yield position, (hit.get("user_input"), hit.get("final_output"))


async def indirect_sources(service, context, run, turns):
    """Bound transitive reads, check each original row, never import its private citations."""
    seen = {}
    linked = []
    while turns:
        wanted = {}
        for turn in turns:
            for position, excerpt in _references(turn):
                if (
                    wanted.setdefault(position, excerpt) != excerpt
                    or seen.get(position, excerpt) != excerpt
                    or len(seen.keys() | wanted.keys()) > HISTORY_SOURCE_MAX_TURNS
                ):
                    raise _denied()
        missing = wanted.keys() - seen.keys()
        if not missing:
            break
        provider = getattr(service, "thread_context_provider", None)
        load = getattr(provider, "linked_history_sources", None)
        factory = getattr(service, "session_factory", None)
        if (
            load is None
            or factory is None
            or not {"workspace_read", "agent_run", "tool_run"} <= context.permissions
            or str(context.user_id) != str(run.created_by)
            or str(context.workspace_id) != str(run.workspace_id)
        ):
            raise _denied()
        async with factory() as session:
            sources = await load(
                session,
                workspace_id=run.workspace_id,
                thread_id=run.thread_id,
                positions=missing,
            )
        if sources.keys() != missing:
            raise _denied()
        ids = {value[0] for value in sources.values()}
        verified = await require_owned_sources(factory, run, ids, with_text=True)
        turns = []
        for position, (key, source) in sources.items():
            if verified.get(str(position)) != canonical_json_hash(list(wanted[position])):
                raise _denied()
            seen[position] = wanted[position]
            if source is not None:
                if source.run_id != key or source.sequence != position:
                    raise _denied()
                turns.append(source)
        linked.extend(turns)
    return tuple(linked)
