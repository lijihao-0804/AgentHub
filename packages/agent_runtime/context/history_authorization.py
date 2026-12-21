"""Checks on the exact sources and messages of one model request."""

from __future__ import annotations

import json

from sqlalchemy import select

from packages.agent_runtime.context.history_runtime import thread_turn_messages
from packages.agent_runtime.context.micro_compact import DEFAULT_PREVIEW_CHARS, _compact_tool_stub
from packages.agent_runtime.context_budget import render_memory_content
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from packages.threads.models import AgentThread, ThreadTurn
from packages.threads.search_projection import history_excerpts


def _invalid():
    return AgentHubError(
        "AGENT_HISTORY_SNAPSHOT_INVALID", "History does not match its source.", 422
    )


async def require_owned_sources(factory, run, run_ids, *, with_text=False):
    """The current and earlier turns must belong to the same owner and agent.

    An agent may publish a newer version between turns. Compare the agent,
    not the two version IDs. Check the bidirectional Turn link and watermark.
    """
    ids = set(run_ids)
    if run.id in ids:
        raise _invalid()
    columns = (ThreadTurn.user_input, AgentRun.final_output) if with_text else ()
    async with factory() as session:
        rows = await session.execute(
            select(AgentRun.id, ThreadTurn.sequence, *columns)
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
        positions, sources = {}, {}
        for key, seq, *values in rows:
            positions[key] = seq
            if with_text and key != run.id:
                if len(values) != 2:
                    raise _unbound()
                question, answer = values
                sources[str(seq)] = canonical_json_hash(
                    list(history_excerpts(question, answer))
                )
    watermark = positions.pop(run.id, None)
    if (
        watermark is None
        or positions.keys() != ids
        or any(seq >= watermark for seq in positions.values())
    ):
        raise AgentHubError("FORBIDDEN", "Thread history is not authorized.", 403)
    return sources if with_text else positions


def _unbound():
    return AgentHubError("FORBIDDEN", "Thread search has no source binding.", 403)


def _result_key(name, call_id, arguments, payload):
    return canonical_json_hash([name, call_id, dict(arguments), payload])


def record_history_result(proofs, call, data, payload, *, search):
    """Bind the actual staged/bounded response and its compacted representation."""
    if search:
        binding = {
            str(hit["sequence"]): canonical_json_hash([hit["user_input"], hit["final_output"]])
            for hit in data["turns"]
        }
    else:
        binding = {data["artifact_ref"].split("-", 2)[1]: "artifact"}
    name, call_id = call["name"], call["tool_call_id"]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    compact = _compact_tool_stub(
        ModelMessage("tool", raw, name=name, tool_call_id=call_id),
        preview_chars=DEFAULT_PREVIEW_CHARS,
    )
    stub = json.loads(compact)
    for view in (payload, stub, {**stub, "truncated": True}):
        proofs[_result_key(name, call_id, call["arguments"], view)] = binding


def is_history_error(payload):
    """Errors contain no result, preview, or nested business payload."""
    return (
        payload.get("status") == "ERROR"
        and payload.get("trust", "UNTRUSTED") == "UNTRUSTED"
        and set(payload) <= {"status", "trust", "error_code", "message", "truncated"}
        and all(isinstance(payload.get(k), (str, type(None))) for k in ("error_code", "message"))
        and type(payload.get("truncated", False)) is bool
    )


def _legacy_search_matches(payload, sources, arguments):
    """Old full hits can be checked directly. Opaque previews require a proof."""
    data = payload.get("data")
    if (
        payload.get("status") != "SUCCESS"
        or payload.get("trust", "UNTRUSTED") != "UNTRUSTED"
        or set(payload) - {"status", "trust", "data"}
        or not isinstance(data, dict)
        or set(data) - {"turns", "query", "match_count"}
        or not isinstance(hits := data.get("turns"), list)
        or type(data.get("match_count")) is not int
        or data["match_count"] != len(hits)
        or not isinstance(data.get("query", ""), str)
        or ((hits or "query" in data) and data.get("query", "") != arguments.get("query", ""))
    ):
        return False
    for hit in hits:
        if not isinstance(hit, dict) or set(hit) - {
            "sequence",
            "turn_index",
            "user_input",
            "final_output",
            "matched_terms",
        }:
            return False
        seq = hit.get("sequence")
        if (
            type(seq) is not int
            or hit.get("turn_index", seq) != seq
            or sources.get(str(seq))
            != canonical_json_hash([hit.get("user_input"), hit.get("final_output")])
            or not isinstance(terms := hit.get("matched_terms", []), list)
            or any(
                not isinstance(term, str) or term.lower() not in data.get("query", "").lower()
                for term in terms
            )
        ):
            return False
    return True


def verify_history_results(messages, search, readers, sources, proofs):
    """Check only live builtin exchanges; historical transcripts have their own scope."""
    calls = {}
    artifacts = False
    for message in messages:
        for call in message.tool_calls:
            calls[call.provider_tool_call_id] = call
        if message.role != "tool":
            continue
        call = calls.pop(message.tool_call_id, None)
        name = message.name or (call.name if call else None)
        if not name:
            continue
        if call and call.name != name and any(
            value == search or value in readers for value in (call.name, name)
        ):
            raise _unbound()
        if name != search and name not in readers:
            continue
        arguments = call.arguments if call else {}
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            raise _unbound() from None
        if not isinstance(payload, dict):
            raise _unbound()
        if set(payload) == {"truncated", "trust"} and (
            payload["truncated"] is True and payload["trust"] == "UNTRUSTED"
        ):
            # This budget marker carries no source text or artifact handle.
            continue
        if is_history_error(payload):
            continue
        data = payload.get("data")
        if name in readers:
            ref = arguments.get("artifact_ref")
            returned = data.get("artifact_ref") if isinstance(data, dict) else None
            if not any(
                isinstance(v, str) and v.strip().startswith("history-") for v in (ref, returned)
            ):
                continue
            artifacts = True
        elif arguments.get("include_tool_results") is True:
            artifacts = True
        key = _result_key(name, message.tool_call_id, arguments, payload)
        if key in proofs:
            binding = proofs[key]
            if not binding or any(
                seq not in sources or digest != ("artifact" if name in readers else sources[seq])
                for seq, digest in binding.items()
            ):
                raise _unbound()
        elif name in readers or not _legacy_search_matches(payload, sources, arguments):
            raise _unbound()
    return artifacts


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
