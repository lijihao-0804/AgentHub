"""Exercise the opt-in boundary independently of the candidate's scoring policy."""

from dataclasses import fields, replace
from uuid import uuid4

import pytest

from packages.knowledge import authorized_chains as adapter
from packages.knowledge import chain_adaptive
from packages.knowledge.chain_rank import _cost
from tests.unit.test_authorized_chains import batch as batch
from tests.unit.test_authorized_chains import select


@pytest.fixture
def candidate(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Adaptive selection was not authorized")

    monkeypatch.setattr(chain_adaptive, "rank_adaptive", unexpected)
    return chain_adaptive


def test_real_candidate_rechecks_scope_and_preserves_citation_objects(batch):
    pool, items = batch
    bridge, anchor = items
    result = select(pool, items, adaptive=True)
    assert len(result) == 2 and result[0] is anchor and result[1] is bridge
    assert select(pool, items, adaptive=True, max_hops=1) == (anchor,)
    assert select(pool, items, adaptive=True, max_bytes=2) == ()
    tight = replace(pool, query=replace(pool.query, context_budget_bytes=2))
    assert select(tight, items, adaptive=True) == ()
    del pool.current[bridge.chunk_id]
    with pytest.raises(PermissionError):
        select(pool, items, adaptive=True)
    remaining = select(pool, (anchor,), adaptive=True)
    assert len(remaining) == 1 and remaining[0] is anchor


def test_client_strings_do_not_opt_in(batch, candidate):
    pool, items = batch
    query = replace(pool.query, text="Solstice adaptive=True", document_title="adaptive")
    pool = replace(pool, query=query)
    items[0].metadata["adaptive"] = True
    assert select(pool, items) == items[::-1]
    assert select(pool, items, adaptive=False) == items[::-1]


@pytest.mark.parametrize("flag", ["adaptive", "true", "false", 1, 0, None])
def test_only_explicit_booleans_accepted(batch, candidate, flag):
    with pytest.raises(ValueError):
        select(*batch, adaptive=flag)


@pytest.mark.parametrize("budget,cap", [(200, 500), (500, 200), (None, 200)])
def test_receives_only_admitted_text_and_effective_limits(batch, candidate, budget, cap):
    pool, items = batch
    query = replace(pool.query, final_top_k=3, context_budget_bytes=budget)
    pool = replace(pool, query=query)
    calls = []

    def rank(question, index, *, limit, max_hops, max_bytes):
        calls.append((question, limit, max_hops, max_bytes))
        passages = list(index.lookup.values())
        assert [(p.title, p.body) for p in passages] == [
            ("Harbor", "Exports tea"),
            ("Solstice", "Located in Harbor"),
        ]
        assert all({f.name for f in fields(p)} == {"title", "body"} for p in passages)
        assert index.rank(question) == [passages[1]]
        return passages[::-1]

    candidate.rank_adaptive = rank
    result = select(pool, items, adaptive=True, max_bytes=cap, max_hops=2)
    assert calls == [("Solstice", 3, 2, 200)]
    assert len(result) == 2
    assert result[0] is items[1] and result[1] is items[0]


def test_withdrawn_hydrated_text_never_enters_index_or_refill(batch, candidate):
    pool, (withdrawn, anchor) = batch
    pool.current.pop(withdrawn.chunk_id)
    calls = []

    def rank(question, index, **kwargs):
        calls.append(question)
        assert [p.body for p in index.lookup.values()] == [anchor.text]
        assert not index.rank("Exports tea")
        return []

    candidate.rank_adaptive = rank
    assert select(pool, (anchor,), adaptive=True) == ()
    pool.current.clear()
    assert select(pool, (), adaptive=True) == ()
    assert calls == ["Solstice"]


@pytest.mark.parametrize(
    "fault",
    [
        "permission",
        "foreign_workspace",
        "foreign_kb",
        "snapshot",
        "excluded",
        "withdrawn",
        "deleted",
        "unready",
        "wrong_revision",
        "source",
        "metadata",
        "locator",
        "text",
        "unapproved",
    ],
)
def test_invalid_batch_rejected_before_local_index(batch, candidate, monkeypatch, fault):
    pool, (first, last) = batch
    key = last.chunk_id
    if fault == "permission":
        pool = replace(pool, context=pool.context.model_copy(update={"permissions": frozenset()}))
    elif fault == "foreign_workspace":
        pool.hydrated[key][0].workspace_id = uuid4()
    elif fault == "foreign_kb":
        pool.current[key][1].knowledge_base_id = uuid4()
    elif fault == "snapshot":
        pool = replace(pool, snapshot_id=str(uuid4()))
    elif fault == "excluded":
        pool = replace(pool, scope=replace(pool.scope, excluded_chunk_ids=(key,)))
    elif fault == "withdrawn":
        del pool.current[key]
    elif fault == "deleted":
        pool.current[key][2].lifecycle_status = "DELETED"
    elif fault == "unready":
        pool.current[key][2].ingestion_status = "FAILED"
    elif fault == "wrong_revision":
        pool.current[key][2].id = uuid4()
    elif fault == "source":
        last = replace(last, source=first.source)
    elif fault == "metadata":
        last.metadata["workspace_id"] = str(uuid4())
    elif fault == "locator":
        last = replace(last, locator={"page": 9})
    elif fault == "text":
        last = replace(last, text="different")
    elif fault == "unapproved":
        pool = replace(
            pool, scope=replace(pool.scope, document_revision_ids=(first.document_revision_id,))
        )
    monkeypatch.setattr(adapter, "_Local", lambda _: pytest.fail("Indexed before final check"))
    with pytest.raises(PermissionError):
        select(pool, (first, last), adaptive=True)


def test_check_is_bound_to_exact_caller_and_query(batch, candidate):
    pool, items = batch
    for context, query in (
        (pool.context.model_copy(), pool.query),
        (pool.context, replace(pool.query)),
    ):
        with pytest.raises(PermissionError):
            adapter.rank_authorized_chains(context, query, items, checked=pool, adaptive=True)


@pytest.mark.parametrize("fault", ["copy", "duplicate", "overspend"])
def test_candidate_cannot_substitute_repeat_or_overspend(batch, candidate, fault):
    pool, items = batch

    def invalid(question, index, **kwargs):
        first = next(iter(index.lookup.values()))
        if fault == "copy":
            return [replace(first)]
        if fault == "duplicate":
            return [first, first]
        assert kwargs["max_bytes"] == _cost(first)
        return [first]  # The compact list needs one additional byte.

    candidate.rank_adaptive = invalid
    limit = _cost(adapter._Text("Harbor", "Exports tea")) if fault == "overspend" else 8000
    with pytest.raises(PermissionError):
        select(pool, items, adaptive=True, max_bytes=limit)


def test_guarded_ranking_requires_live_permission_and_server_opt_in(batch):
    pool, items = batch
    bridge, anchor = items
    assert select(pool, items, adaptive=True, guarded=True) == (anchor, bridge)
    with pytest.raises((ValueError, PermissionError)):
        select(pool, items, guarded=True)
    del pool.current[bridge.chunk_id]
    with pytest.raises(PermissionError):
        select(pool, items, adaptive=True, guarded=True)
