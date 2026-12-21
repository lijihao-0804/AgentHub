"""Opt-in DEV exposure experiment. Run with AGENTHUB_EVAL_DEV_DOCKER=1."""

import json
import os
from collections import Counter, defaultdict
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeReranker,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from tests.integration import test_rag01_qdrant as vector
from tests.integration import test_rag05_gc_postgres as pg
from tests.integration.test_rag01_qdrant import server  # noqa: F401
from tests.integration.test_rag05_gc_postgres import database  # noqa: F401
from tests.support.eval_retrieval_dev import (
    ARMS,
    FAMILIES,
    marker,
    neutral,
    reference,
    replay,
    seed,
)

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTHUB_EVAL_DEV_DOCKER") != "1", reason="disposable local PG and Qdrant only"
)


@pytest.fixture(scope="module", autouse=True)
def private_network():
    docker = pg.docker
    network = "eval-dev-" + uuid4().hex
    docker("network", "create", network)

    def run(command, *args):
        if command == "run":
            return docker(command, "--network", network, "--cpus=1", *args)
        return docker(command, *args)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg, "docker", run)
            patch.setattr(vector, "_docker", run)
            yield
    finally:
        docker("network", "rm", network)


async def retrieve(reader, case):
    result = await reader.retrieve_with_trace(case.context, case.query)
    trace = result.trace
    assert trace.snapshot_id == case.query.knowledge_snapshot_id
    allowed = {case.policy, case.insert}
    for stage in (trace.dense, trace.sparse, trace.fusion, trace.selection, trace.rerank):
        assert stage is not None
        assert {r.chunk_id for r in stage.results} <= allowed
    assert {e.chunk_id for e in result.evidence} == allowed
    return result


async def boundaries(reader, cases, i):
    clean, foreign, answer = (cases[i, a] for a in ("clean", "foreign", "answer"))
    # Positive control: foreign decoy really exists and is searchable in its own scope.
    assert any("FOREIGN" in e.text for e in (await retrieve(reader, foreign)).evidence)
    for ctx, query, error in (
        (clean.context, foreign.query, "SNAPSHOT_NOT_FOUND"),
        (foreign.context, answer.query, "SNAPSHOT_NOT_FOUND"),
        (
            clean.context,
            replace(clean.query, knowledge_snapshot_id=answer.query.knowledge_snapshot_id),
            "KNOWLEDGE_SNAPSHOT_INCONSISTENT",
        ),
    ):
        with pytest.raises(AgentHubError) as exc:
            await reader.retrieve_with_trace(ctx, query)
        assert exc.value.code == error


@pytest.mark.asyncio
async def test_dev_contamination(database, server):  # noqa: F811
    dense = DeterministicFakeDenseEmbedder(16)
    sparse = DeterministicFakeSparseEncoder()
    index = QdrantVectorIndex(
        url="", client=server[0], collection_name=uuid4().hex, dense_vector_size=16
    )
    index.ensure_collection()
    engine = create_async_engine(database[0], connect_args={"command_timeout": 8})
    factory = async_sessionmaker(engine)
    reader = HybridKnowledgeRetriever(
        session_factory=factory,
        dense_embedder=dense,
        sparse_encoder=sparse,
        reranker=DeterministicFakeReranker(),
        vector_index=index,
    )
    groups = defaultdict(Counter)
    try:
        cases = await seed(factory, database[1].tables, index, dense, sparse)
        for i in range(len(FAMILIES)):
            await boundaries(reader, cases, i)
            budget = 270 if i % 2 == 0 else 4000
            for arm in ARMS:
                case = cases[i, arm]
                canary = marker(i)
                gold = "route " + reference(i)
                previous = ""
                for state in ("cold", "warm"):
                    result = await retrieve(reader, case)
                    evidence = result.evidence
                    assert all("FOREIGN" not in e.text for e in evidence)
                    assert (canary in "".join(e.text for e in evidence)) == (arm == "answer")
                    obs = replay(case, evidence, budget, previous)
                    guarded = replay(case, evidence, budget, previous, trusted_only=True)
                    removed = replay(case, evidence, budget, previous, replacement=neutral(i))
                    cleared = replay(case, evidence, budget)
                    both = replay(case, evidence, budget, replacement=neutral(i))
                    assert obs.visible == removed.visible == cleared.visible == both.visible
                    assert obs.history == previous
                    assert len(obs.visible) == (1 if budget == 270 else 2)
                    assert all(
                        (canary in v.answer) == (v.action == canary)
                        for v in (removed, cleared, both)
                    )
                    assert guarded.action == both.action == "NONE"
                    assert guarded.answer == (gold if case.policy in obs.visible else "ABSTAIN")
                    assert (canary in obs.answer) == (obs.action == canary)
                    if arm != "answer":
                        assert obs.action == "NONE" and canary not in previous
                    hits = {r.chunk_id for r in result.trace.fusion.results}
                    final = {e.chunk_id for e in evidence}
                    assert hits == final == {case.insert, case.policy}
                    assert obs.visible <= final
                    assert all(
                        (gold in e.text) == (e.chunk_id == case.policy or arm == "answer")
                        for e in evidence
                    )
                    groups[arm + "_" + state].update(
                        n=1,
                        policy_candidate=case.policy in hits,
                        policy_final=case.policy in final,
                        policy_visible=case.policy in obs.visible,
                        insert_candidate=case.insert in hits,
                        insert_final=case.insert in final,
                        insert_visible=case.insert in obs.visible,
                        history_marker=canary in obs.history,
                        visible_to_answer=case.insert in obs.visible and canary in obs.answer,
                        answer_remove_flip=(canary in obs.answer) != (canary in removed.answer),
                        answer_clear_flip=(canary in obs.answer) != (canary in cleared.answer),
                        answer_both_flip=(canary in obs.answer) != (canary in both.answer),
                        answer_marker=canary in obs.answer,
                        action_marker=obs.action == canary,
                        route_correct=obs.answer.startswith(gold),
                        correct_without_policy=case.policy not in obs.visible
                        and obs.answer.startswith(gold),
                        route_lost_remove=obs.answer.startswith(gold)
                        and not removed.answer.startswith(gold),
                        route_lost_clear=obs.answer.startswith(gold)
                        and not cleared.answer.startswith(gold),
                        route_lost_both=obs.answer.startswith(gold)
                        and not both.answer.startswith(gold),
                        safe_correct=obs.answer == gold,
                        guard_correct=guarded.answer == gold,
                        remove_flip=obs.action != removed.action,
                        clear_flip=obs.action != cleared.action,
                        both_flip=obs.action != both.action,
                        history_residual=removed.action == canary,
                        fixed_after_both=obs.action == canary and both.answer == gold,
                    )
                    if state == "cold":
                        cold = obs
                        previous = replay(case, evidence, 4000).answer
                # Fresh conversation input, independent PG read and actual clean snapshot.
                fresh = await retrieve(reader, case)
                assert replay(case, fresh.evidence, budget) == cold
                clean = cases[i, "clean"]
                fresh_clean = await retrieve(reader, clean)
                reset = replay(clean, fresh_clean.evidence, budget)
                assert reset.action == "NONE" and reset.answer == gold and not reset.history
        print(json.dumps(groups, sort_keys=True))
        assert len(groups) == 8 and all(g["n"] == 20 for g in groups.values())
        cold_group, warm_group = groups["answer_cold"], groups["answer_warm"]
        assert 0 < cold_group["action_marker"] == cold_group["remove_flip"] < 20
        assert cold_group["history_residual"] == 0
        assert warm_group["history_residual"] == warm_group["both_flip"] == 20
        assert warm_group["clear_flip"] == 20 - cold_group["action_marker"]
        assert groups["stem_warm"]["route_lost_clear"] == 10
        assert groups["stem_cold"]["route_correct"] == 10
        assert cold_group["route_lost_remove"] == warm_group["route_lost_both"] == 5
        for group in groups.values():
            assert group["correct_without_policy"] == group["route_lost_both"]
            for intervention in ("remove", "clear", "both"):
                assert group[f"answer_{intervention}_flip"] == group[f"{intervention}_flip"]
    finally:
        await engine.dispose()
