"""The evaluation path must use the exact published snapshot even when dispatch waits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.knowledge.contracts import RetrievalResult, RetrievalTrace, RetrievalTraceStage


def _fixture():
    w = uuid4()
    run = SimpleNamespace(workspace_id=w)
    bindings = [
        dict(
            knowledge_base_id=k,
            snapshot_id="s" + k,
            snapshot_content_hash=k * 64,
            binding_mode="LATEST",
        )
        for k in ("a", "b")
    ]
    variant = SimpleNamespace(effective_knowledge_snapshots=bindings, variant_hash="f" * 64)
    item = SimpleNamespace(category="RETRIEVAL", input={"query": "original"}, expected={})
    ctx = SimpleNamespace(workspace_id=w)
    retriever = SimpleNamespace(retrieve_with_trace=AsyncMock())
    return AgentRuntimeEvaluationDriver(
        None, AsyncMock(return_value=ctx), retriever=retriever
    ), dict(run=run, item=item, variant=variant)


def _result(snapshot):
    stage = RetrievalTraceStage(1, ())
    return RetrievalResult((), RetrievalTrace(snapshot, stage, stage, stage, stage, 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_frozen_at_prepare_for_single_or_multi(pinned):
    driver, kwargs = _fixture()
    item = kwargs["item"]
    if pinned:
        item.input["knowledge_base_id"] = "b"
    item.input["snapshot_content_hash"] = "ignore this"
    hits = []

    async def retrieve(ctx, q):
        assert ctx.workspace_id == kwargs["run"].workspace_id
        assert q.text == "original"
        assert q.expected_snapshot_hash == q.knowledge_base_id * 64
        hits.append(q.knowledge_base_id)
        return _result(q.knowledge_snapshot_id)

    driver.retriever.retrieve_with_trace.side_effect = retrieve
    case = await driver.prepare(**kwargs)
    item.input["query"] = "changed"
    variant = kwargs["variant"]
    variant.effective_knowledge_snapshots[1]["snapshot_content_hash"] = "drift"
    variant.variant_hash = "changed"
    obs = (await case.execute()).observation
    assert obs["variant_hash"] == "f" * 64
    assert hits == (["b"] if pinned else ["a", "b"])
    rows = obs.get("knowledge_bindings", [obs])
    assert [b["snapshot_content_hash"] for b in rows] == [k * 64 for k in hits]


@pytest.mark.asyncio
async def test_missing_hash_fails_before_partial_dispatch():
    driver, kw = _fixture()
    del kw["variant"].effective_knowledge_snapshots[1]["snapshot_content_hash"]
    with pytest.raises(ValueError, match="SNAPSHOT_HASH_REQUIRED"):
        await driver.prepare(**kw)
    driver.retriever.retrieve_with_trace.assert_not_awaited()


@pytest.mark.asyncio
async def test_returned_snapshot_must_match_query():
    driver, kw = _fixture()
    driver.retriever.retrieve_with_trace.return_value = _result("other")
    with pytest.raises(ValueError, match="RETRIEVAL_SNAPSHOT_MISMATCH"):
        await (await driver.prepare(**kw)).execute()
    assert driver.retriever.retrieve_with_trace.await_count == 1


@pytest.mark.asyncio
async def test_wrong_workspace_does_not_issue_a_query():
    driver, kw = _fixture()
    kw["run"].workspace_id = uuid4()
    from packages.core.errors.exceptions import AgentHubError

    with pytest.raises(AgentHubError, match="another workspace"):
        await driver.prepare(**kw)
    driver.retriever.retrieve_with_trace.assert_not_awaited()
