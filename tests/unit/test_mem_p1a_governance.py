"""Offline checks against real SQL predicates with a local vector fixture."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.routes.agents import _memory_response
from apps.api.schemas.agents import MemoryConfigRequest
from packages.core.errors.exceptions import AgentHubError
from packages.memory.contracts import MemorySnapshotIntegrityError
from packages.memory.models import WorkspaceMemory
from packages.memory.rendering import memory_entry
from packages.memory.selection_policy import apply_memory_selection_policy
from packages.memory.service import MemoryAdminService
from packages.memory.store import SqlAlchemyMemoryStore, content_hash
from tests.unit.test_memory_atomic_admission import _admit

pytestmark = pytest.mark.asyncio


class OfflineVectors:
    def __init__(self):
        self.seen = []

    def embed_query(self, text):
        return (1.0, 0.0)

    def embed_documents(self, texts):
        self.seen.extend(texts)
        return [(1.0, 0.0) if "window" in t else (0.0, 1.0) for t in texts]


@pytest.fixture
def db():
    import packages.control_plane.models  # noqa: F401
    import packages.threads.models  # noqa: F401

    engine = create_engine("sqlite://")
    with Session(engine) as session:
        sql = session.connection().exec_driver_sql
        # SQLite lacks PG's column-specific SET NULL and JSONB defaults.
        sql(
            "CREATE TABLE workspace_memories ("
            + ",".join(
                f"{c.name} "
                + {
                    "salience": "INTEGER DEFAULT 1",
                    "created_at": "TEXT DEFAULT CURRENT_TIMESTAMP",
                    "updated_at": "TEXT DEFAULT CURRENT_TIMESTAMP",
                }.get(c.name, "TEXT")
                for c in WorkspaceMemory.__table__.columns
            )
            + ")"
        )
        sql("CREATE TABLE agents (workspace_id TEXT, id TEXT)")
        workspace, agent, user = uuid4(), uuid4(), uuid4()
        sql("INSERT INTO agents VALUES (?, ?)", (workspace.hex, agent.hex))

        class Adapter:
            def add(self, row):
                session.add(row)

            async def flush(self):
                session.flush()

            async def commit(self):
                session.commit()

            async def refresh(self, row):
                session.refresh(row)

            async def scalars(self, stmt):
                return session.scalars(stmt)

            async def execute(self, stmt):
                return session.execute(stmt)

            async def scalar(self, stmt):
                return session.scalar(stmt)

        @asynccontextmanager
        async def factory():
            yield Adapter()

        def add(content, kind="FACT", owner=user, **kw):
            now = datetime.now(UTC)
            row = WorkspaceMemory(
                id=uuid4(),
                workspace_id=workspace,
                agent_id=agent,
                owner_user_id=owner,
                kind=kind,
                status="ACTIVE",
                content=content,
                content_hash=content_hash(content),
                salience=1,
                created_at=now,
                updated_at=now,
                **kw,
            )
            session.add(row)
            return row

        yield SimpleNamespace(
            add=add,
            factory=factory,
            adapter=Adapter(),
            context=SimpleNamespace(
                permissions={"agent_run"}, workspace_id=str(workspace), user_id=str(user)
            ),
            keys=dict(workspace_id=workspace, agent_id=agent, owner_user_id=user),
        )
    engine.dispose()


async def test_scope_before_embedding_and_atomic_replay(db):
    target = db.add("window seating only", condition="business trips", scope_tags=["work"])
    db.add("other window seating", condition="family")
    db.add("expired window seating", expires_at=datetime.now(UTC) - timedelta(days=1))
    vectors = OfflineVectors()
    store = SqlAlchemyMemoryStore(db.factory, embedder=vectors)
    assert not await store.select(**db.keys, query="seat", limit=1)
    selected = await store.select(**db.keys, query="seat", limit=1, active_scope_tags=(" WORK ",))
    assert vectors.seen == [target.content]
    entry = memory_entry(selected[0])
    assert "business trips" in entry["content"]
    assert set(entry) == {"id", "kind", "content"}
    payload = {"note": "background", "memories": [entry]}
    for budget, ids in [(1, ()), (4096, (str(target.id),))]:
        result = _admit(payload, context=8192, memory_pool=budget)
        assert result.memory_admission.admitted_ids == ids
    frozen = dict(
        memory_ids=(target.id,), memory_content_hashes={str(target.id): selected[0].content_hash}
    )
    target.status = "INVALIDATED"
    assert memory_entry((await store.load(**db.keys, **frozen))[0]) == entry
    target.condition = "changed"
    with pytest.raises(MemorySnapshotIntegrityError):
        await store.load(**db.keys, **frozen)


async def test_private_shared_precedence_and_read_only_views(db):
    pref = db.add("Prefer first class flights", "PREFERENCE")
    pref.salience = 900
    rule = db.add("Economy flights only", "CONSTRAINT", None)
    other = db.add("Prefer strong coffee", "PREFERENCE")
    db.add("Unrelated shared detail", owner=None)
    db.add("Other user flights", "CONSTRAINT", uuid4())
    store = SqlAlchemyMemoryStore(db.factory)
    args = dict(**db.keys, query="flights coffee", limit=8)
    assert (await store.select(**args))[0].id == pref.id
    mixed = await store.select(**args, include_shared_constraints=True)
    assert [m.id for m in mixed] == [rule.id, other.id]
    assert mixed[0].shared_constraint and pref.status == "ACTIVE"
    rule.thread_id = uuid4()
    rule.source_run_id = uuid4()
    rule.provenance = {"evidence": "private source"}
    response = _memory_response(rule)
    assert response.thread_id is response.source_run_id is None
    assert not response.provenance and rule.provenance
    assert not await store.load(**db.keys, memory_ids=(rule.id,))
    assert (
        await store.load(**db.keys, memory_ids=(rule.id,), include_shared_constraints=True)
        == mixed[:1]
    )
    service = MemoryAdminService()
    for scope, count in [("private", 2), ("shared", 2), ("all", 4)]:
        page = await service.list_for_agent(
            db.adapter, db.context, agent_id=rule.agent_id, scope=scope, limit=1
        )
        assert page.total == count and len(page.items) == 1
    with pytest.raises(AgentHubError):
        await service.invalidate(db.adapter, db.context, agent_id=rule.agent_id, memory_id=rule.id)


async def test_long_bank_recall_at_one_and_explicit_lexical_policy(db):
    target = db.add("Prefer window seats")
    for i in range(99):
        db.add(f"unrelated item {i}").salience = 5
    vectors = OfflineVectors()
    args = dict(**db.keys, query="靠窗座位", limit=1)
    cold = SqlAlchemyMemoryStore(db.factory, embedder=vectors, semantic_threshold=101)
    assert (await cold.select(**args))[0].id != target.id and not vectors.seen
    store = SqlAlchemyMemoryStore(db.factory, embedder=vectors, semantic_threshold=100)
    result = await store.select(**args)
    assert result[0].id == target.id and len(vectors.seen) == 100
    policy = MemoryConfigRequest(long_term_memory=True, selection_policy="hybrid_v1")
    assert apply_memory_selection_policy(
        result, query=args["query"], policy=policy.selection_policy
    )
    assert not apply_memory_selection_policy(
        result, query=args["query"], policy="lexical_overlap_v1"
    )
    remote = OfflineVectors()
    remote.base_url = "https://example.invalid"
    await SqlAlchemyMemoryStore(db.factory, embedder=remote).select(**args)
    assert not remote.seen


@pytest.mark.parametrize(
    "metadata",
    [
        {"condition": " "},
        {"scope_tags": [" "]},
        {"condition": "sk-" + "x" * 40},
        {"scope_tags": ["sk-" + "x" * 40]},
    ],
)
async def test_metadata_rejected_before_write(db, metadata):
    with pytest.raises(AgentHubError) as exc:
        await MemoryAdminService().create(
            db.adapter,
            db.context,
            agent_id=db.keys["agent_id"],
            content="Prefer window seating",
            **metadata,
        )
    assert exc.value.status_code == 422


async def test_manual_scope_round_trip_and_collision(db):
    service = MemoryAdminService()
    args = dict(agent_id=db.keys["agent_id"], content="Book aisle seats")
    entry = await service.create(db.adapter, db.context, **args, scope_tags=[" WORK ", "Work"])
    assert _memory_response(entry).scope_tags == ["work"]
    with pytest.raises(AgentHubError) as exc:
        await service.create(db.adapter, db.context, **args)
    assert exc.value.status_code == 409
    assert entry.salience == 1 and entry.scope_tags == ["work"]


async def test_late_embedding_failure_discards_partial_scores(db):
    class TruncatedVectors(OfflineVectors):
        def embed_documents(self, texts):
            if self.seen:
                return []
            return super().embed_documents(texts)

    target = db.add("Prefer aisle seats")
    for i in range(256):
        db.add(f"window number {i}")
    store = SqlAlchemyMemoryStore(db.factory, embedder=TruncatedVectors())
    result = await store.select(**db.keys, query="aisle", limit=1)
    assert result[0].id == target.id and not result[0].semantic_match


async def test_condition_only_requires_exact_trusted_tag(db):
    target = db.add("Prefer aisle seats", condition="Family")
    store = SqlAlchemyMemoryStore(db.factory)
    args = dict(**db.keys, query="family aisle", limit=1)
    assert not await store.select(**args)
    assert not await store.select(**args, active_scope_tags=("family_trip",))
    assert (await store.select(**args, active_scope_tags=("family",)))[0].id == target.id
