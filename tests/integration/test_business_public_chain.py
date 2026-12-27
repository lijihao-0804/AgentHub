"""Public worker excerpts through PG retrieval and a signed, synthetic interview.

The consent ledger and signer stand in for the issuing site. Workspace membership
alone does not establish authorship, and a retrieved snippet cannot grant consent.
"""

from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from qdrant_client import QdrantClient
from sqlalchemy import select

from apps.api.app import create_app
from apps.api.knowledge_dependencies import get_retrieval_components
from packages.core.config.settings import Settings
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeReranker,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.composition import RetrievalComponents
from packages.knowledge.contracts import VectorRecord
from packages.knowledge.models import DocumentChunk
from packages.knowledge.point_ids import deterministic_point_id
from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_lesson import _status
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_project_materials import _body
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)
from tests.support.team8_auth import session_token
from tests.support.wiki import add_source, seed_wiki

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

# Verbatim expressions from AgentHub 0545942b apps/worker/health.py (ConsumerHealth)
# and apps/api/worker_health.py (_consumer). Only the review notes are fictional.
_WRITE = (
    "我核对了按队列写入的消费心跳。HEARTBEAT_TTL = 15\n"
    'self.client.set(heartbeat_key(queue), "1", ex=HEARTBEAT_TTL)'
)
_READ = (
    "我只核验消费心跳过期，并未编写续签逻辑。ttl = await client.ttl(heartbeat_key(queue))\n"
    'return "healthy" if type(ttl) is int and 0 <= ttl <= HEARTBEAT_TTL else "degraded"'
)
_TEAM = "TeamOnly 消费心跳续签前检查订阅。if not consumer.task_consumer.consuming_from(queue):"
_UNSELECTED = "NotShared 我也检查了消费心跳关闭流程。HEARTBEAT_TTL"


async def _index_sources(factory, index, kb):
    dense = DeterministicFakeDenseEmbedder(dimension=16)
    sparse = DeterministicFakeSparseEncoder()
    async with factory() as session:
        chunks = (
            await session.scalars(
                select(DocumentChunk).where(DocumentChunk.knowledge_base_id == kb)
            )
        ).all()
    index.ensure_collection()
    index.upsert(
        [
            VectorRecord(
                point_id=deterministic_point_id(chunk.chunk_id),
                chunk_id=chunk.chunk_id,
                dense=dense.embed_query(chunk.text),
                sparse=sparse.encode_query(chunk.text),
                payload={
                    "chunk_id": chunk.chunk_id,
                    "workspace_id": str(chunk.workspace_id),
                    "knowledge_base_id": str(kb),
                    "document_revision_id": str(chunk.document_revision_id),
                },
            )
            for chunk in chunks
        ]
    )
    return RetrievalComponents(dense, sparse, DeterministicFakeReranker(), index)


async def _retrieve(client, factory, index, user, outsider, kb):
    app = client._transport.app
    components = await _index_sources(factory, index, kb)
    app.dependency_overrides[get_retrieval_components] = lambda: components

    async def auth(context):
        token = await session_token(factory, UUID(str(context.user_id)), app.state.settings)
        return {"Authorization": "Bearer " + token}

    base = f"/api/v1/workspaces/{user.workspace_id}/knowledge-bases/{kb}"
    snapshot = await client.post(base + "/snapshots", headers=await auth(user))
    assert snapshot.status_code == 201, snapshot.text
    query = {
        "knowledge_snapshot_id": snapshot.json()["id"],
        "query": "消费心跳 HEARTBEAT_TTL heartbeat_key queue consuming_from",
        "min_rerank_score": 0.5,
        "final_top_k": 4,
    }
    path = base + "/retrieval/playground"
    denied = await client.post(path, headers=await auth(outsider), json=query)
    assert denied.status_code == 404
    _absent(("HEARTBEAT_TTL", "TeamOnly", "NotShared"), denied.text)
    result = await client.post(path, headers=await auth(user), json=query)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["snapshot_id"] == query["knowledge_snapshot_id"]
    assert all(data["stages"][name]["results"] for name in ("dense", "sparse", "rerank"))
    return {row["document_revision_id"]: row["snippet"] for row in data["evidence"]}


async def test_only_confirmed_review_notes_reach_persisted_interview(db_factory, monkeypatch):
    user, kb, _, _ = await seed_wiki(db_factory)
    outsider, _, _, _ = await seed_wiki(db_factory)
    # Keys are server-side revision IDs, not ranking positions or claims in the text.
    originals = {}
    authors = {}
    for note, author in (
        (_WRITE, user.user_id),
        (_READ, user.user_id),
        (_TEAM, None),
        (_UNSELECTED, user.user_id),
    ):
        revision = await add_source(db_factory, user, kb, note)
        originals[str(revision.id)] = note
        authors[str(revision.id)] = author
    write, read, team, _ = originals
    selected = {write: "S5", team: "S6", read: "S8"}
    # The dedicated Coach deployment intentionally rejects workspace routes.
    # Complete the authenticated KB request before classroom installs its token.
    workspace = create_app(Settings(testing=True, database_url=TEST_DATABASE_URL))
    workspace.state.db_session_factory = db_factory
    assert not workspace.state.dedicated_coach
    async with AsyncClient(
        transport=ASGITransport(app=workspace), base_url="http://test"
    ) as kb_api:
        index = QdrantVectorIndex(
            url=":memory:",
            collection_name="public-worker",
            dense_vector_size=16,
            client=QdrantClient(":memory:"),
        )
        try:
            retrieved = await _retrieve(kb_api, db_factory, index, user, outsider, kb)
        finally:
            index.close()
        assert retrieved == originals
        material = "".join(
            f"【{label}】本人：{retrieved[key]}"
            for key, label in selected.items()
            if authors[key] == user.user_id
        )
        assert material == f"【S5】本人：{_WRITE}【S8】本人：{_READ}"

    client, service, model = await classroom(db_factory, monkeypatch)
    assert client._transport.app.state.dedicated_coach
    # The issuing site maps each synthetic KB identity to a distinct opaque subject.
    subjects = {context.user_id: str(uuid4()) for context in (user, outsider)}
    assert len(subjects) == 2
    headers = service | {"X-Coach-Subject": subjects[user.user_id]}
    other = service | {"X-Coach-Subject": subjects[outsider.user_id]}
    monkeypatch.setattr(
        client._transport.app.state.settings, "coach_project_strategy", "progressive"
    )
    _script(monkeypatch, model, ("A",))
    async with client:
        path, thread = await _open(client, headers)
        foreign, _ = await _open(client, other)
        body = _body(headers, path, material)
        secret = body["learning_context"]["signature"]
        for target, expected in ((path, 404), (foreign, 403)):
            denied = await client.post(target + "/turns/stream", headers=other, json=body)
            assert denied.status_code == expected
            _absent((secret, "HEARTBEAT_TTL", "消费心跳"), denied.text)
        assert not model.requests
        run, turn, events = await _post(client, path, headers, body)
        assert len(model.requests) == 1
        prompt = model.requests[0].messages[-1].content
        assert "消费心跳" in prompt and "并未编写续签逻辑" in prompt
        assert "heartbeat_key(queue)" in prompt and "0 <= ttl <= HEARTBEAT_TTL" in prompt
        _absent(("TeamOnly", "NotShared", secret, *originals), (prompt, model.requests[0].messages))
        question = (
            "【S5】【S8】只看核验范围，针对失效，"
            "把请求放在失效前后各执行一次，哪条结果能证明边界处没有继续放行？"
        )
        assert _check_text(events, question, live=True) == [question]
        status = await _status(client, headers, path, thread, run, question)
        assert (await client.get(f"{path}/runs/{run}", headers=other)).status_code == 404
        again, replay_turn, replay = await _post(client, path, headers, body)
        assert (again, replay_turn, len(model.requests)) == (run, turn, 1)
        _check_text(replay, question, live=False)
        _absent((secret, "TeamOnly", "NotShared", "HEARTBEAT_TTL"), (events, status, replay))
