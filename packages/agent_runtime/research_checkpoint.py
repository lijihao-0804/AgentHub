"""Recover completed children of one re-entered graph node, including receipts."""

import json
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, select, update

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_projection import _aggregate_usage
from packages.core.canonical.json_hash import canonical_json_hash

_MAX_CHILD_BYTES = 2 * 1024 * 1024


def _encode(value):
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    raise TypeError("Unsupported checkpoint value")


class ResearchCheckpoint:
    """Fence in-flight sends by writer and Run lease. Terminal slots are immutable.

    This is private checkpoint state. The normal graph checkpoint takes over
    after observation. A later round replaces this bounded map, and terminal
    completion clears it once the outcomes are known. Uncertain children
    retain their receipts for reconciliation. No child input, provider key
    or call ID is a lookup key.
    """

    def __init__(self, graph, state, arguments, evidence, incomplete):
        self.graph = graph
        self.state = state
        self.evidence = evidence
        self.incomplete = incomplete
        self.round = state["model_round_count"]
        self.binding = canonical_json_hash(
            {
                "schema": 1,
                "spec": graph.run.resolved_spec_hash,
                "step_sequence": self.round,
                "arguments": arguments,
                "snapshots": state.get("effective_knowledge_snapshots", []),
            }
        )
        self.completed = {}
        self.sources = {}
        self.writer = uuid4().hex

    @property
    def completed_traces(self):
        # JSON object order is not task order. Preserve slot precedence on replay.
        return [
            child["trace"] for slot in range(3) if (child := self.completed.get(self._key(slot)))
        ]

    def completed_followup(self, slot, sid, role, owner):
        child = self.completed.get(self._key(slot))
        if not child or not child.get("session"):
            return False
        return (
            child["trace"]["session_id"] == sid
            and child["session"]["role"] == role
            and child["session"]["owner"] == owner
        )

    def _filters(self, *, closing_cancelled=False):
        run = self.graph.run
        owner = self.graph.execution_owner_token
        return (
            AgentRun.workspace_id == run.workspace_id,
            AgentRun.id == run.id,
            AgentRun.status.in_(("RUNNING", "CANCEL_REQUESTED"))
            if closing_cancelled
            else AgentRun.status == "RUNNING",
            AgentRun.execution_owner == owner,
            # now() is frozen at transaction start, including time waiting for a row lock.
            *([AgentRun.execution_lease_expires_at > func.clock_timestamp()] if owner else []),
        )

    def _key(self, slot):
        return canonical_json_hash({"binding": self.binding, "slot": slot})

    def _read(self, payload):
        if not payload:
            return {}
        if payload["step_sequence"] < self.round:
            if any(c["trace"].get("unknown") for c in payload["results"].values()):
                raise ValueError("Unresolved previous child dispatch")
            return {}
        if payload["step_sequence"] != self.round or payload["binding"] != self.binding:
            raise ValueError("Child checkpoint binding changed")
        return payload["results"]

    async def prepare(self):
        async with self.graph.service.session_factory() as session:
            payload = (
                await session.execute(select(AgentRun.subtask_checkpoints).where(*self._filters()))
            ).scalar_one()
        self.completed = self._read(payload)
        # A child may finish before read_execute publishes its graph update.
        # Restore the shared high-water mark once, never sum sibling copies.
        if payload:
            self.state["physical_read_count"] = max(
                self.state.get("physical_read_count", 0), payload.get("physical_read_count", 0)
            )
        records = self.state.setdefault("usage_records", [])
        restored = {r.get("child_receipt") for r in records}
        for slot in range(3):
            child = self.completed.get(self._key(slot))
            if not child:
                continue
            for record in child["receipts"]:
                if record["child_receipt"] in restored:
                    continue
                if record["cost"] is not None:
                    record["cost"]["amount"] = Decimal(record["cost"]["amount"])
                records.append(record)
                restored.add(record["child_receipt"])
            self.evidence.extend(child["evidence"])
            if child["unpriced"]:
                self.incomplete.add(slot)
        self.graph.usage_records = records

    def restore(self, slot, sessions):
        child = self.completed.get(self._key(slot))
        if not child:
            return None
        trace = child["trace"]
        if child["session"] is not None:
            sessions.entries[trace["session_id"]] = child["session"]
            sessions.prune()
        return trace, child["charged"]

    def receipts(self, slot):
        return [
            row
            for row in self.state.get("usage_records", [])
            if row.get("child_binding") == self.binding and row["worker_slot"] == slot
        ]

    async def mark_pending(self, slot):
        # The process may die after a paid send, even on Runs without a ledger.
        # Older readers also stop on trace.unknown. Never store a partial answer.
        await self._write(
            slot,
            {
                "writer": self.writer,
                "trace": {"unknown": True},
                "receipts": self.receipts(slot),
                "unpriced": True,
                "evidence": [],
                "session": None,
            },
        )

    async def save(self, slot, trace, sessions, charged):
        child = {
            "trace": trace,
            "session": sessions.entries.get(trace["session_id"]),
            "receipts": self.receipts(slot),
            "charged": charged,
            "unpriced": slot in self.incomplete,
            "evidence": self.sources.get(slot, []),
        }
        await self._write(slot, child)

    def _parent_usage(self, results):
        # Expired owners are fenced without re-entering the graph or _complete_run.
        # Project only committed sibling receipts, never another coroutine's
        # mutable in-memory hold. The parent and earlier rounds are already in state.
        records = [
            row
            for row in self.state.get("usage_records", [])
            if row.get("child_binding") != self.binding
        ]
        for child in results.values():
            records.extend(child["receipts"])
        usage = _aggregate_usage(records)
        usage.pop("cache_hit_rate", None)  # derived by _run_result, not a column
        return usage

    async def _write(self, slot, child):
        key = self._key(slot)
        # A committed parent cancellation may precede child cleanup. Only
        # finish a cancelled slot under the same lease, never start a send.
        closing = child["trace"].get("cancelled") is True and child["trace"].get("failed") is True
        filters = self._filters(closing_cancelled=closing)
        raw = json.dumps(child, default=_encode, ensure_ascii=False, allow_nan=False)
        if len(raw.encode()) > _MAX_CHILD_BYTES:
            raise ValueError("Child checkpoint exceeds the storage limit")
        async with self.graph.service.session_factory() as session:
            async with session.begin():
                payload = (
                    await session.execute(
                        select(AgentRun.subtask_checkpoints).where(*filters).with_for_update()
                    )
                ).scalar_one()
                results = self._read(payload)
                if closing and key not in results:
                    raise ValueError("Missing pending child dispatch")
                if key in results and results[key].get("writer") != self.writer:
                    raise ValueError("Concurrent child completion")
                results = {**results, key: json.loads(raw)}
                saved = await session.execute(
                    update(AgentRun)
                    .where(*filters)
                    .values(
                        subtask_checkpoints={
                            "step_sequence": self.round,
                            "binding": self.binding,
                            "results": results,
                            "physical_read_count": max(
                                (payload or {}).get("physical_read_count", 0),
                                self.state.get("physical_read_count", 0),
                            ),
                        },
                        model_step_count=func.greatest(AgentRun.model_step_count, self.round),
                        tool_call_count=func.greatest(
                            AgentRun.tool_call_count, self.state.get("tool_call_count", 0)
                        ),
                        **self._parent_usage(results),
                    )
                )
                if saved.rowcount != 1:
                    raise ValueError("Child checkpoint lease lost")
