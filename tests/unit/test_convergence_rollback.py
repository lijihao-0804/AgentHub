"""Offline publication and restore with a historical plan and live access checks."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.publish import AgentPublishService, _resolved_spec
from packages.agent_runtime.runtime_service import AgentRunService
from packages.agent_templates import AgentTemplate, get_template, registry
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.models import Document, DocumentRevision, KnowledgeSnapshotItem
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.wiki.models import WikiCompilation, WikiSourceRevocation
from packages.wiki.service import WikiService, publication_hash
from tests.unit.test_wiki_binding_publish import (
    _base_spec_kwargs,
    _binding,
    _compilation,
    _publish_context,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def history(monkeypatch):
    base = _publish_context()
    fields = base.model_dump()
    fields["organization"]["principal"]["user_id"] = str(uuid4())
    fields["permissions"] = {"knowledge_edit", "knowledge_run", "agent_run"}
    context = type(base).model_validate(fields)
    row = _compilation()
    row.workspace_id = UUID(context.workspace_id)
    row.compiler_spec = {"plan": {"model": "retained"}, "excluded_revision_ids": []}
    row.identity_hash = canonical_json_hash(
        {
            "schema_version": 1,
            "spec": row.compiler_spec,
            "source_snapshot_id": str(row.source_snapshot_id),
            "source_hash": row.source_snapshot_hash,
        }
    )
    rev = NS(id=uuid4(), document_id=uuid4(), lifecycle_status="ACTIVE", ingestion_status="READY")
    source = dict(
        chunk_id="sample",
        document_id=str(rev.document_id),
        document_revision_id=str(rev.id),
        locator="p1",
    )
    pages = [
        dict(
            page_key="a",
            title="A",
            kind="topic",
            markdown="old",
            relations=[],
            claims=[dict(source, quote="sample", conflict=False)],
        )
    ]
    row.content_hash = publication_hash(row, pages)
    monkeypatch.setattr(WikiService, "_page_rows", AsyncMock(return_value=pages))
    monkeypatch.setattr(
        WikiService, "_chunks", AsyncMock(return_value=[dict(source, text="sample")])
    )
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=NS(content_hash=row.source_snapshot_hash)),
    )
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "_current_revisions",
        AsyncMock(side_effect=AssertionError("historical read resolved LATEST")),
    )
    session = AsyncMock()
    session.scalar.return_value = row
    revoked = set()
    reads = []

    async def select_rows(stmt):
        entity = stmt.column_descriptions[0]["entity"]
        reads.append(entity)
        return {
            KnowledgeSnapshotItem: [rev.id],
            DocumentRevision: [rev],
            WikiSourceRevocation: list(revoked),
            WikiCompilation: [row],
        }[entity]

    session.scalars.side_effect = select_rows
    return NS(
        row=row,
        rev=rev,
        pages=pages,
        context=context,
        session=session,
        revoked=revoked,
        reads=reads,
        args=(session, context, row.knowledge_base_id, row.id),
    )


async def test_template_and_latest_publication_restore_as_one_frozen_spec(history, monkeypatch):
    h = history
    template = get_template("support")
    snapshot = json.loads(json.dumps(template.snapshot()))
    inputs = _base_spec_kwargs()
    agent = inputs["agent"]
    agent.workspace_id = h.row.workspace_id
    agent.system_prompt = template.system_prompt
    h.session.scalar.return_value = _binding("LATEST")
    pin = await AgentPublishService()._resolve_wiki_binding(h.session, h.context, agent)
    spec = _resolved_spec(**inputs, wiki_binding=pin)
    version = NS(
        workspace_id=h.row.workspace_id,
        resolved_spec=json.loads(json.dumps(spec)),
        spec_schema_version=spec["spec_schema_version"],
        resolved_spec_hash=canonical_json_hash(spec),
    )
    original = verified_agent_spec(version)
    monkeypatch.setitem(registry._TEMPLATES, template.key, replace(template, system_prompt="new"))
    agent.system_prompt = get_template(template.key).system_prompt
    assert (
        canonical_json_hash(_resolved_spec(**inputs, wiki_binding=pin))
        != version.resolved_spec_hash
    )
    restored = verified_agent_spec(version)
    assert restored == original
    assert (
        restored.system_prompt
        == AgentTemplate.restore(
            snapshot, key=template.key, expected_revision=template.revision
        ).system_prompt
    )
    h.session.scalar.return_value = h.row
    h.reads.clear()
    resolve = AgentRunService._resolve_effective_wiki_publications
    assert await resolve(h.session, h.context, restored) == [
        {k: v for k, v in pin.items() if k != "schema_version"}
    ]
    assert WikiCompilation not in h.reads
    h.revoked.add(h.rev.id)
    with pytest.raises(AgentHubError, match="revoked") as exc:
        await resolve(h.session, h.context, restored)
    assert exc.value.code == "WIKI_PUBLICATION_REVOKED"
    version.resolved_spec["wiki_binding"]["publication_hash"] = "0" * 64
    with pytest.raises(AgentHubError) as exc:
        verified_agent_spec(version)
    assert exc.value.code == "AGENT_VERSION_INTEGRITY_ERROR"


async def test_republish_retains_original_and_checks_live_tombstones_after_lock(history):
    h = history
    before = deepcopy(vars(h.row))
    service = WikiService()
    assert await service.publish(*h.args) is h.row
    assert vars(h.row) == before
    h.reads.clear()
    h.revoked.add(h.rev.id)
    with pytest.raises(AgentHubError) as error:
        await service.publish(*h.args)
    assert error.value.code == "WIKI_SOURCE_REVOKED"
    assert h.reads == [KnowledgeSnapshotItem, DocumentRevision, WikiSourceRevocation]
    locked = h.session.scalars.await_args_list[-2].args[0]
    assert "FOR SHARE" in str(locked.compile(dialect=postgresql.dialect()))
    h.session.commit.assert_not_awaited()


async def test_ready_to_published_then_historical_retry(history, monkeypatch):
    h = history
    h.row.status = "READY"
    h.row.published_at = None
    current = AsyncMock(return_value=[h.rev])
    monkeypatch.setattr(KnowledgeSnapshotService, "_current_revisions", current)
    h.session.scalar.side_effect = lambda stmt: (
        None if stmt.column_descriptions[0]["entity"] is Document else h.row
    )
    h.session.add = Mock()
    retained = deepcopy(h.row.compiler_spec)
    service = WikiService()
    published = await service.publish(*h.args)
    assert published.status == "PUBLISHED" and published.published_at is not None
    when = published.published_at
    current.assert_awaited()
    current.side_effect = AssertionError("retry must not select today's revisions")
    restored = await service.publish(*h.args)
    assert restored.published_at == when
    assert restored.compiler_spec == retained
    assert restored.content_hash == publication_hash(restored, h.pages)
    h.session.commit.assert_awaited_once()
    h.session.add.assert_called_once()


@pytest.mark.parametrize("permission", ["knowledge_run", "knowledge_edit"])
async def test_publish_requires_both_current_permissions(history, permission):
    h = history
    reduced = h.context.model_copy(update={"permissions": h.context.permissions - {permission}})
    with pytest.raises(AgentHubError) as error:
        await WikiService().publish(h.session, reduced, *h.args[2:])
    assert error.value.status_code == 403
    h.session.scalar.assert_not_awaited()


@pytest.mark.parametrize("drift", ["plan", "exclusions", "pages"])
async def test_historical_publication_rejects_drift(history, drift):
    h = history
    if drift == "pages":
        h.pages[0]["markdown"] = "new"
    elif drift == "exclusions":
        h.revoked.add(h.rev.id)
        h.row.compiler_spec["excluded_revision_ids"].append(str(h.rev.id))
    else:
        h.row.compiler_spec["plan"]["model"] = "new"
    service = WikiService()
    for operation in (service.publish, service.pages):
        with pytest.raises(AgentHubError) as error:
            await operation(*h.args)
        assert error.value.code == (
            "WIKI_CONTENT_INCONSISTENT" if drift == "pages" else "WIKI_SPEC_MISMATCH"
        )
    h.session.commit.assert_not_awaited()
