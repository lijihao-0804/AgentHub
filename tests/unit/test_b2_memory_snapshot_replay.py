"""B2: a run is given its memories once, and keeps them.

Memory is mutable and runs are replayable, and those two facts fight. A run
that pauses for an approval and resumes an hour later, a run replayed to
explain itself, an evaluation comparing memory-on against memory-off -- all of
them re-enter PREPARE, and if PREPARE re-queried, each would silently see a
different belief set than the one that produced the answer being explained.

So the first PREPARE freezes the chosen ids into the run row, and every later
PREPARE *loads those ids* -- including ones that have since been superseded or
invalidated, because the question a replay answers is "what was this run
given", not "what would it be given now". ADR-011.

These exercise ``_AgentRunGraph._memories`` against a selector that records
which of its two methods was called, which is the only thing that
distinguishes the two branches from the outside.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextCategory,
    ContextMessage,
)
from packages.agent_runtime.runtime import _AgentRunGraph, _categorize_messages
from packages.core.errors.exceptions import AgentHubError
from packages.memory.contracts import (
    MemorySnapshotIntegrityError,
    SelectedMemory,
    memory_content_hash,
)
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_m4d_context_budget import _policy


class _RecordingSelector:
    """Answers both Protocol methods and remembers which one was asked."""

    def __init__(self, memories: tuple[SelectedMemory, ...]) -> None:
        self._memories = memories
        self.select_calls = 0
        self.load_calls: list[tuple[UUID, ...]] = []
        self.load_hashes: list[dict[UUID, str] | None] = []

    async def select(
        self,
        *,
        workspace_id,
        agent_id,
        query,
        limit,
        owner_user_id=None,
        active_scope_tags=(),
        include_shared_constraints=False,
    ):
        self.select_calls += 1
        return self._memories[:limit]

    async def load(
        self,
        *,
        workspace_id,
        memory_ids,
        memory_content_hashes=None,
        agent_id=None,
        owner_user_id=None,
        include_shared_constraints=False,
    ):  # noqa: ANN001
        self.load_calls.append(tuple(memory_ids))
        self.load_hashes.append(memory_content_hashes)
        by_id = {item.id: item for item in self._memories}
        return tuple(by_id[mid] for mid in memory_ids if mid in by_id)


class _FakeSession:
    """Just enough to let the snapshot UPDATE run without a database."""

    def __init__(self, statements: list[object]) -> None:
        self._statements = statements

    async def execute(self, statement):  # noqa: ANN001
        self._statements.append(statement)

    async def commit(self) -> None:
        return None


def _session_factory(statements: list[object]):
    @asynccontextmanager
    async def factory():
        yield _FakeSession(statements)

    return factory


def _spec(*, long_term_memory: bool) -> SimpleNamespace:
    """Stands in for a FrozenAgentSpec: `_memories` reads `runtime` and nothing else."""

    return SimpleNamespace(runtime={"memory": {"long_term_memory": long_term_memory}})


def _graph(selector, *, snapshot: dict | None = None, statements: list | None = None):
    service = SimpleNamespace(
        memory_selector=selector,
        session_factory=_session_factory(statements if statements is not None else []),
    )
    run = SimpleNamespace(
        id=uuid4(),
        input_text="what did we decide about Fridays?",
        effective_memory_snapshot=snapshot if snapshot is not None else {},
    )
    return _AgentRunGraph.__new__(_AgentRunGraph), service, run


async def _memories(graph_service_run, spec, *, workspace_id, agent_id):
    graph, service, run = graph_service_run
    graph.service = service
    graph.run = run
    run.workspace_id = workspace_id
    run.created_by = getattr(run, "created_by", uuid4())
    graph.context = SimpleNamespace(
        workspace_id=str(workspace_id), user_id=str(run.created_by), permissions={"agent_run"}
    )
    return await _AgentRunGraph._memories(graph, spec, workspace_id=workspace_id, agent_id=agent_id)


def _some(count: int) -> tuple[SelectedMemory, ...]:
    return tuple(
        SelectedMemory(id=uuid4(), kind="FACT", content=f"durable fact {i}", salience=1)
        for i in range(count)
    )


@pytest.mark.asyncio
async def test_the_switch_being_off_costs_nothing_at_all() -> None:
    # The common path: every agent has this off until someone turns it on, and
    # an off agent must not even reach the selector.
    selector = _RecordingSelector(_some(3))
    messages, metadata = await _memories(
        _graph(selector), _spec(long_term_memory=False), workspace_id=uuid4(), agent_id=uuid4()
    )

    assert messages == []
    assert metadata is None
    assert selector.select_calls == 0
    assert selector.load_calls == []


@pytest.mark.asyncio
async def test_the_first_prepare_selects_and_writes_the_snapshot() -> None:
    selector = _RecordingSelector(_some(3))
    statements: list[object] = []
    bundle = _graph(selector, statements=statements)

    messages, metadata = await _memories(
        bundle, _spec(long_term_memory=True), workspace_id=uuid4(), agent_id=uuid4()
    )

    assert selector.select_calls == 1
    assert selector.load_calls == []
    assert metadata == {"memory_count": 3, "replayed_from_snapshot": False}
    assert len(messages) == 1
    assert statements, "the snapshot must be persisted, not only held in memory"

    snapshot = bundle[2].effective_memory_snapshot
    assert snapshot["selected_at"]
    assert len(snapshot["memory_ids"]) == 3
    assert snapshot["memory_content_hashes"] == {
        str(item.id): memory_content_hash(item.content) for item in selector._memories
    }


@pytest.mark.asyncio
async def test_a_second_prepare_replays_the_snapshot_instead_of_reselecting() -> None:
    memories = _some(3)
    selector = _RecordingSelector(memories)
    bundle = _graph(selector, statements=[])
    spec = _spec(long_term_memory=True)
    workspace_id, agent_id = uuid4(), uuid4()

    await _memories(bundle, spec, workspace_id=workspace_id, agent_id=agent_id)
    _, metadata = await _memories(bundle, spec, workspace_id=workspace_id, agent_id=agent_id)

    assert selector.select_calls == 1, "selection happens once per run, not once per PREPARE"
    assert selector.load_calls == [tuple(item.id for item in memories)]
    assert selector.load_hashes == [
        {str(item.id): memory_content_hash(item.content) for item in memories}
    ]
    assert metadata == {"memory_count": 3, "replayed_from_snapshot": True}


@pytest.mark.asyncio
async def test_a_legacy_id_only_snapshot_stays_on_the_legacy_load_contract() -> None:
    memory = _some(1)[0]
    selector = _RecordingSelector((memory,))
    bundle = _graph(
        selector,
        snapshot={
            "selected_at": "2026-09-22T00:00:00+00:00",
            "memory_ids": [str(memory.id)],
        },
    )

    _, metadata = await _memories(
        bundle, _spec(long_term_memory=True), workspace_id=uuid4(), agent_id=uuid4()
    )

    assert selector.load_hashes == [None]
    assert metadata == {"memory_count": 1, "replayed_from_snapshot": True}


@pytest.mark.asyncio
async def test_selecting_nothing_is_recorded_and_is_not_reselected() -> None:
    # The reason the snapshot is an object and not a bare list: an empty list
    # and "not selected yet" are both falsy, and telling them apart is the
    # whole determinism claim.
    selector = _RecordingSelector(())
    bundle = _graph(selector, statements=[])
    spec = _spec(long_term_memory=True)

    messages, first = await _memories(bundle, spec, workspace_id=uuid4(), agent_id=uuid4())
    _, second = await _memories(bundle, spec, workspace_id=uuid4(), agent_id=uuid4())

    assert messages == []
    assert first == {"memory_count": 0, "replayed_from_snapshot": False}
    assert second["replayed_from_snapshot"] is True
    assert selector.select_calls == 1


@pytest.mark.asyncio
async def test_a_memory_invalidated_after_the_run_started_is_still_replayed() -> None:
    # A human switching a memory off must not retroactively change what an
    # already-running run was given, or "why did it say that" stops being
    # answerable.
    memories = _some(2)
    selector = _RecordingSelector(memories)
    bundle = _graph(selector, statements=[])
    spec = _spec(long_term_memory=True)
    await _memories(bundle, spec, workspace_id=uuid4(), agent_id=uuid4())

    # The store would now no longer return the first one to `select`.
    selector._memories = memories[1:]

    messages, metadata = await _memories(bundle, spec, workspace_id=uuid4(), agent_id=uuid4())

    # `load` was asked for both ids: the snapshot decides, not the store's
    # current view. What comes back is whatever still exists, which is the
    # store's business -- the run's business is to ask for the frozen set.
    assert selector.load_calls[-1] == tuple(item.id for item in memories)
    assert metadata["replayed_from_snapshot"] is True
    assert len(messages) == 1


@pytest.mark.asyncio
async def test_hash_mismatch_fails_closed_with_stable_error() -> None:
    class _BrokenSelector(_RecordingSelector):
        async def load(
            self,
            *,
            workspace_id,
            memory_ids,
            memory_content_hashes=None,
            agent_id=None,
            owner_user_id=None,
            include_shared_constraints=False,
        ):
            raise MemorySnapshotIntegrityError("hash mismatch")

    memory = _some(1)[0]
    snapshot = {
        "selected_at": "2026-09-22T00:00:00+00:00",
        "memory_ids": [str(memory.id)],
        "memory_content_hashes": {str(memory.id): "0" * 64},
    }
    bundle = _graph(_BrokenSelector((memory,)), snapshot=snapshot)

    with pytest.raises(AgentHubError) as raised:
        await _memories(
            bundle,
            _spec(long_term_memory=True),
            workspace_id=uuid4(),
            agent_id=uuid4(),
        )

    assert raised.value.code == "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR"


@pytest.mark.asyncio
async def test_malformed_hash_map_fails_closed_before_selector_load() -> None:
    memory = _some(1)[0]
    selector = _RecordingSelector((memory,))
    bundle = _graph(
        selector,
        snapshot={
            "selected_at": "2026-09-22T00:00:00+00:00",
            "memory_ids": [str(memory.id)],
            "memory_content_hashes": ["not-a-map"],
        },
    )

    with pytest.raises(AgentHubError) as raised:
        await _memories(
            bundle,
            _spec(long_term_memory=True),
            workspace_id=uuid4(),
            agent_id=uuid4(),
        )

    assert raised.value.code == "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR"
    assert selector.load_calls == []


@pytest.mark.asyncio
async def test_hash_aware_snapshot_never_retries_as_id_only() -> None:
    memory = _some(1)[0]
    calls: list[dict | None] = []

    class _StrictSelector(_RecordingSelector):
        async def load(
            self,
            *,
            workspace_id,
            memory_ids,
            memory_content_hashes=None,
            agent_id=None,
            owner_user_id=None,
            include_shared_constraints=False,
        ):  # noqa: ANN001
            calls.append(memory_content_hashes)
            if memory_content_hashes is None:
                raise AssertionError("hashed snapshots must never use the ID-only path")
            raise TypeError("selector implementation failure")

    bundle = _graph(
        _StrictSelector((memory,)),
        snapshot={
            "selected_at": "2026-09-22T00:00:00+00:00",
            "memory_ids": [str(memory.id)],
            "memory_content_hashes": {str(memory.id): memory_content_hash(memory.content)},
        },
    )

    with pytest.raises(TypeError, match="selector implementation failure"):
        await _memories(
            bundle,
            _spec(long_term_memory=True),
            workspace_id=uuid4(),
            agent_id=uuid4(),
        )

    assert calls == [{str(memory.id): memory_content_hash(memory.content)}]


@pytest.mark.asyncio
async def test_only_ids_present_in_the_admitted_memory_message_are_touched() -> None:
    class _TouchingSelector(_RecordingSelector):
        def __init__(self, memories):  # noqa: ANN001
            super().__init__(memories)
            self.touched: list[UUID] = []

        async def touch(self, *, workspace_id, memory_ids):  # noqa: ANN001
            self.touched.extend(memory_ids)

    memories = _some(2)
    selector = _TouchingSelector(memories)
    graph, service, run = _graph(selector)
    graph.service = service
    graph.run = run
    workspace_id = uuid4()
    graph.context = SimpleNamespace(workspace_id=str(workspace_id))
    state = {"memory_ids": (memories[0].id, memories[1].id)}
    admitted = _policy(
        context=2_000,
        max_tokens=1,
        config=ContextBudgetConfig(reserved_output_tokens=1, max_memory_tokens=1_000),
    ).admit(
        [
            ContextMessage(
                ModelMessage(
                    role="system",
                    content=json.dumps(
                        {
                            "memories": [
                                {
                                    "id": str(memories[1].id),
                                    "kind": memories[1].kind,
                                    "content": memories[1].content,
                                }
                            ]
                        }
                    ),
                ),
                ContextCategory.MEMORY,
            )
        ]
    )

    await graph._touch_admitted_memories(state, admitted)

    assert selector.touched == [memories[1].id]


@pytest.mark.asyncio
async def test_what_reaches_the_window_is_one_evictable_memory_message() -> None:
    # The two halves joined up: what `_memories` returns has to categorize as
    # MEMORY once PREPARE splices it in after the system prefix.
    selector = _RecordingSelector(_some(4))
    messages, _ = await _memories(
        _graph(selector, statements=[]),
        _spec(long_term_memory=True),
        workspace_id=uuid4(),
        agent_id=uuid4(),
    )
    spliced = [
        ModelMessage(role="system", content="runtime policy"),
        ModelMessage(role="system", content="agent prompt"),
        *messages,
        ModelMessage(role="user", content="the question being asked now"),
    ]

    categorized = _categorize_messages(spliced, memory_message_count=len(messages))

    assert [item.category for item in categorized] == [
        ContextCategory.RUNTIME_POLICY,
        ContextCategory.SYSTEM_PROMPT,
        ContextCategory.MEMORY,
        ContextCategory.CURRENT_USER_TASK,
    ]
    assert len(json.loads(messages[0].content)["memories"]) == 4
