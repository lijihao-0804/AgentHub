"""In-memory post-authorization selection with real retrieval types."""

from dataclasses import replace
from uuid import uuid4

import pytest

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.knowledge import authorized_chains as adapter
from packages.knowledge.citation_qa import _select_evidence
from packages.knowledge.contracts import RetrievalQuery, RetrievedEvidence, VectorScope
from packages.knowledge.models import Document, DocumentChunk, DocumentRevision


@pytest.fixture
def batch():
    ws, kb, snapshot = uuid4(), uuid4(), uuid4()
    context = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="request", trace_id="trace", user_id="reader"),
            organization_id="org",
            org_role="member",
        ),
        workspace_id=str(ws),
        permissions=frozenset({"knowledge_run"}),
    )
    query = RetrievalQuery("Solstice", str(kb), str(snapshot))
    hydrated, current, evidence = {}, {}, []
    for name, text in (("Harbor", "Exports tea"), ("Solstice", "Located in Harbor")):
        doc, rev, key = uuid4(), uuid4(), str(uuid4())
        base = dict(workspace_id=ws, knowledge_base_id=kb)
        chunk = DocumentChunk(
            **base,
            chunk_id=key,
            document_id=doc,
            document_revision_id=rev,
            text=text,
            locator={"page": 2},
        )
        hydrated[key] = (
            chunk,
            Document(**base, id=doc, name=name),
            DocumentRevision(
                **base,
                id=rev,
                document_id=doc,
                ingestion_status="READY",
                lifecycle_status="RETIRED",
            ),
        )
        # The final SQL check projects only these identifiers.
        current[key] = (DocumentChunk(chunk_id=key), Document(id=doc), DocumentRevision(id=rev))
        evidence.append(
            RetrievedEvidence(
                str(doc),
                str(rev),
                key,
                f"document:{doc}/revision:{rev}",
                dict(chunk.locator),
                text,
                0.3,
                0.7,
                {"document_name": name},
            )
        )
    scope = VectorScope(str(ws), str(kb), tuple(e.document_revision_id for e in evidence))
    return adapter.CheckedPool(context, query, scope, str(snapshot), hydrated, current), tuple(
        evidence
    )


def select(pool, items, **options):
    return adapter.rank_authorized_chains(pool.context, pool.query, items, checked=pool, **options)


def test_preserves_original_citation_identity(batch):
    pool, items = batch
    ranked = select(pool, items)
    assert ranked == items[::-1]
    numbered = _select_evidence(ranked, max_chars=500)
    assert numbered[0].evidence is items[1]
    assert numbered[1].evidence is items[0]
    assert select(pool, items, max_bytes=2) == ()
    assert select(replace(pool, query=replace(pool.query, context_budget_bytes=2)), items) == ()


def test_no_expansion_or_refill(batch):
    pool, items = batch
    anchor = items[1]
    # The hydrated map still has Harbor. It must never enter the ranking.
    pool.current.pop(items[0].chunk_id)
    assert select(pool, (anchor,)) == (anchor,)
    assert select(replace(pool, query=replace(pool.query, text="unrelated")), (anchor,)) == ()
    pool.current.clear()
    assert select(pool, ()) == ()


@pytest.mark.parametrize(
    "fault",
    [
        "workspace",
        "kb",
        "snapshot",
        "no_grant",
        "unknown",
        "missing_scope",
        "withdrawn",
        "unapproved",
        "deleted",
        "wrong_doc",
        "wrong_rev",
        "foreign_chunk",
        "excluded",
        "duplicate",
        "locator",
        "body",
        "title",
        "unloaded",
        "spoof",
    ],
)
def test_entire_batch_rejected_before_ranking(batch, fault, monkeypatch):
    pool, items = batch
    monkeypatch.setattr(adapter, "rank_chains", lambda *a, **kw: pytest.fail("ranked too soon"))
    first, item = items
    key = item.chunk_id
    if fault == "workspace":
        pool = replace(pool, scope=replace(pool.scope, workspace_id=str(uuid4())))
    elif fault == "kb":
        pool = replace(pool, scope=replace(pool.scope, knowledge_base_id=str(uuid4())))
    elif fault == "snapshot":
        pool = replace(pool, snapshot_id=str(uuid4()))
    elif fault in ("no_grant", "unknown"):
        permissions = frozenset() if fault == "no_grant" else None
        pool = replace(pool, context=pool.context.model_copy(update={"permissions": permissions}))
    elif fault == "missing_scope":
        pool = replace(pool, scope=None)
    elif fault == "withdrawn":
        del pool.current[key]
    elif fault == "unapproved":
        pool = replace(
            pool, scope=replace(pool.scope, document_revision_ids=(first.document_revision_id,))
        )
    elif fault == "deleted":
        pool.hydrated[key][2].lifecycle_status = "DELETED"
    elif fault == "wrong_doc":
        pool.current[key][1].id = uuid4()
    elif fault == "wrong_rev":
        pool.current[key][2].id = uuid4()
    elif fault == "foreign_chunk":
        pool.hydrated[key][0].workspace_id = uuid4()
    elif fault == "excluded":
        pool = replace(pool, query=replace(pool.query, excluded_chunk_ids=(key,)))
    elif fault == "duplicate":
        item = first
    elif fault == "locator":
        item = replace(item, locator={"page": 7})
    elif fault == "body":
        item = replace(item, text="different")
    elif fault == "title":
        item.metadata["document_name"] = "different"
    elif fault == "unloaded":
        del vars(pool.hydrated[key][0])["text"]
    elif fault == "spoof":
        item.metadata["workspace_id"] = str(uuid4())
    with pytest.raises(PermissionError):
        select(pool, (first, item))


def test_cannot_replay_proof_for_different_call(batch):
    pool, items = batch
    with pytest.raises(PermissionError):
        adapter.rank_authorized_chains(pool.context.model_copy(), pool.query, items, checked=pool)
    with pytest.raises(PermissionError):
        adapter.rank_authorized_chains(pool.context, replace(pool.query), items, checked=pool)


@pytest.mark.parametrize(
    "field,value",
    [
        ("lifecycle_status", "DELETED"),
        ("ingestion_status", None),
        ("workspace_id", uuid4()),
        ("document_id", uuid4()),
    ],
)
def test_conflicting_loaded_recheck_columns(batch, field, value):
    pool, items = batch
    setattr(pool.current[items[0].chunk_id][2], field, value)
    with pytest.raises(PermissionError):
        select(pool, items)


def test_duplicate_text_under_different_ids(batch):
    pool, (first, second) = batch
    chunk, doc, _ = pool.hydrated[second.chunk_id]
    doc.name = first.metadata["document_name"]
    chunk.text = first.text
    second = replace(second, text=first.text, metadata=dict(first.metadata))
    with pytest.raises(ValueError, match="Duplicate"):
        select(pool, (first, second))


def test_han_fallback_preserves_evidence(batch):
    pool, (first, second) = batch
    pool.hydrated[first.chunk_id][0].text = "绿茶"
    first = replace(first, text="绿茶")
    pool = replace(pool, query=replace(pool.query, text="茶"))
    assert select(pool, (first, second), max_hops=1) == (first,)
    assert select(pool, (first, second)) == (first, second)


@pytest.mark.parametrize("copy", [False, True])
def test_invalid_ranker_output_rejected(batch, monkeypatch, copy):
    pool, items = batch

    def invalid(question, index, **kwargs):
        item = next(iter(index.lookup.values()))
        return [replace(item)] if copy else [item, item]

    monkeypatch.setattr(adapter, "rank_chains", invalid)
    with pytest.raises(PermissionError):
        select(pool, items)
