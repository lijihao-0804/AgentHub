"""Synthetic PostgreSQL inventory and restore. No vector store, files or provider."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from packages.agent_runtime.models import AgentKnowledgeBinding
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.lifecycle_inventory import lifecycle_inventory
from packages.knowledge.models import DocumentChunk, DocumentRevision
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.knowledge.vector_gc_postgres import _FENCED
from packages.wiki.service import WikiService
from tests.integration.test_m4a_publish import (
    TEST_DATABASE_URL,
    async_database_url,
    create_base,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


async def _published(factory):
    publisher = AgentPublishService()
    async with factory() as session:
        base = await create_base(session, uuid4().hex)
        ws, kb = base["workspace_id"], base["knowledge_base_id"]
        agent = await publisher.create_draft(
            session,
            base["context"],
            name="Test",
            system_prompt="PRIVATE_PROMPT",
            model_profile_id=base["profile_id"],
        )
        session.add(
            AgentKnowledgeBinding(
                workspace_id=ws,
                agent_id=agent.id,
                knowledge_base_id=kb,
                binding_mode="PINNED",
                snapshot_id=base["snapshot_id"],
            )
        )
        await session.commit()
        published = await publisher.publish(session, base["context"], agent.id)
        old = (
            await session.scalars(
                select(DocumentRevision).where(DocumentRevision.workspace_id == ws)
            )
        ).one()
        old.lifecycle_status = "RETIRED"
        common = dict(workspace_id=ws, knowledge_base_id=kb, document_id=old.document_id)
        revisions = [old]
        for number in (2, 3):
            revision = DocumentRevision(
                **common,
                revision_number=number,
                original_filename="PRIVATE_FILE",
                blob_key=f"private/{uuid4()}",
                media_type="text/plain",
                file_size=4,
                lifecycle_status="ACTIVE" if number == 3 else "RETIRED",
                ingestion_status="READY",
            )
            revisions.append(revision)
            session.add(revision)
        await session.flush()
        for revision in revisions:
            session.add(
                DocumentChunk(
                    **common,
                    document_revision_id=revision.id,
                    ordinal=0,
                    chunk_id=canonical_json_hash(str(revision.id)),
                    text="PRIVATE_CONTENT",
                    normalized_content_hash=canonical_json_hash("PRIVATE_CONTENT"),
                )
            )
        await session.commit()
        return base, published.id, old.id


@pytest.mark.asyncio
async def test_retired_pin_revocation_and_restored_inventory(db_factory):
    base, version, old = await _published(db_factory)
    ws, kb, snapshot = base["workspace_id"], base["knowledge_base_id"], base["snapshot_id"]
    actor = base["context"].organization.principal

    async def inventory(factory):
        return await lifecycle_inventory(factory, workspace_id=ws, principal=actor)

    before = await inventory(db_factory)
    revisions = {r["revision_number"]: r for r in before["revisions"]}
    assert not before["cleanup_allowed"] and all(
        not r["cleanup_allowed"] for r in revisions.values()
    )
    assert revisions[1]["lifecycle"] == "RETIRED" and not revisions[1]["wiki_revoked"]
    assert revisions[1]["published_version_ids"] == [str(version)]
    assert revisions[1]["snapshot_ids"] == [str(snapshot)]
    assert revisions[1]["retention"] == "protected"
    assert revisions[2]["retention"] == "review_required"
    assert "active" in revisions[3]["retention_reasons"]
    async with db_factory() as session:
        resolved = await KnowledgeSnapshotService().resolve_snapshot(
            session, base["context"], kb, snapshot
        )
        assert resolved.content_hash == before["snapshots"][0]["content_hash"]
        editor = base["context"].model_copy(update={"permissions": frozenset({"knowledge_edit"})})
        await WikiService().revoke_source(session, editor, kb, old)
    after = await inventory(db_factory)
    assert "PRIVATE_" not in json.dumps(after)
    assert after["inventory_hash"] != before["inventory_hash"]
    assert after["snapshots"] == before["snapshots"]
    revoked = next(r for r in after["revisions"] if r["revision_id"] == str(old))
    assert revoked["wiki_revoked"] and "revoked" in revoked["retention_reasons"]
    assert revoked["published_version_ids"] == [str(version)]

    # Shadow the inventory's inputs on a disposable connection only. A restore
    # omitting the revocation set must disagree even with intact snapshots.
    engine = create_async_engine(async_database_url(TEST_DATABASE_URL), poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            restored = async_sessionmaker(conn, expire_on_commit=False)
            for table in _FENCED:
                column = "id" if table == "workspaces" else "workspace_id"
                condition = "FALSE" if table == "wiki_source_revocations" else f"{column}=:ws"
                await conn.execute(
                    text(
                        f"CREATE TEMP TABLE {table} AS "
                        f"SELECT * FROM public.{table} WHERE {condition}"
                    ),
                    {"ws": ws},
                )
            await conn.commit()
            assert (await inventory(restored))["inventory_hash"] != after["inventory_hash"]
            await conn.execute(
                text(
                    "INSERT INTO pg_temp.wiki_source_revocations "
                    "SELECT * FROM public.wiki_source_revocations WHERE workspace_id=:ws"
                ),
                {"ws": ws},
            )
            await conn.commit()
            assert await inventory(restored) == after
            await conn.execute(
                text("UPDATE pg_temp.knowledge_snapshots SET content_hash=:bad WHERE id=:id"),
                {"bad": "0" * 64, "id": snapshot},
            )
            await conn.commit()
            with pytest.raises(ValueError, match="Inconsistent snapshot membership"):
                await inventory(restored)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_membership_is_required_even_for_cached_principal(db_factory):
    async with db_factory() as session:
        base = await create_base(session, uuid4().hex, materialize_snapshot=False)
        other = await create_base(session, uuid4().hex, materialize_snapshot=False)
    ws, org, user = base["workspace_id"], base["organization_id"], other["user_id"]
    actor = other["context"].organization.principal

    async def read(workspace):
        return await lifecycle_inventory(db_factory, workspace_id=workspace, principal=actor)

    with pytest.raises(AgentHubError) as denied:
        await read(ws)
    assert denied.value.status_code == 403
    async with db_factory.begin() as session:
        session.add(OrganizationMembership(organization_id=org, user_id=user, role="MEMBER"))
        await session.flush()
        session.add(
            WorkspaceMembership(
                workspace_id=ws, organization_id=org, user_id=user, role="DEVELOPER"
            )
        )
    assert len((await read(ws))["revisions"]) == 1
    with pytest.raises(AgentHubError) as inactive_family:
        await lifecycle_inventory(db_factory, workspace_id=ws, principal=actor, family_id=uuid4())
    assert inactive_family.value.status_code == 403
    async with db_factory.begin() as session:
        membership = await session.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == ws, WorkspaceMembership.user_id == user
            )
        )
        membership.role = "VIEWER"
    with pytest.raises(AgentHubError) as denied:
        await read(ws)
    assert denied.value.status_code == 403
