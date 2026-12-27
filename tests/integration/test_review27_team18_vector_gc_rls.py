"""Opt-in isolated role fixture. The index and cooldown are entirely synthetic."""

import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text

from apps.worker import runtime
from apps.worker.tasks import vector_gc as task
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.vector_gc import VectorPage
from packages.knowledge.vector_gc_postgres import _FENCED
from tests.integration.test_workspace_rls import A, B, cluster, production_settings, pytestmark
from tests.unit.test_review27_team4_vector_gc import point

__all__ = ["cluster", "pytestmark"]


def test_registered_gc_worker_sees_committed_history_and_keeps_writes_safe(cluster, monkeypatch):
    admin, url = cluster
    config = production_settings(url, worker=True)
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(runtime, "_WORKER_RUNTIME", worker)
    monkeypatch.setattr(runtime, "get_settings", lambda: config)
    monkeypatch.setattr(task, "get_settings", lambda: config)
    missing = uuid4()
    monkeypatch.setenv(
        "AGENTHUB_VECTOR_GC", json.dumps({str(A): "dry_run", str(missing): "dry_run"})
    )
    index = Mock(spec=QdrantVectorIndex, collection_name="preview")
    candidate = point(A)
    index.gc_page.return_value = VectorPage(1, (candidate,), None)
    monkeypatch.setattr(
        task, "production_retrieval_components", lambda _: SimpleNamespace(index=index)
    )
    monkeypatch.setattr(task, "_claim_preview", Mock(return_value=True))
    with admin.begin() as conn:
        conn.exec_driver_sql("GRANT SELECT(id) ON workspaces TO agenthub_control")
        conn.exec_driver_sql("GRANT SELECT ON " + ",".join(_FENCED) + " TO agenthub_worker")
    try:
        worker.initialize(config)
        assert task.gc_knowledge_vectors(str(B))["status"] == "disabled"
        with pytest.raises(RuntimeError, match="ownership"):
            task.gc_knowledge_vectors(str(missing))
        index.gc_page.assert_not_called()
        first = task.gc_knowledge_vectors(str(A))
        assert first["status"] == "dry_run" and first["candidates"] == 1 and first["digest"]
        assert not first["apply_enabled"] and first["submitted"] == 0
        with admin.begin() as writer:
            writer.execute(
                text("""
                INSERT INTO agent_run_retention_archives(workspace_id,run_id,source_table,payload)
                VALUES (:ws,:run,'run_steps',jsonb_build_array(CAST(:revision AS text)))
            """),
                {"ws": A, "run": uuid4(), "revision": candidate.document_revision_id},
            )
            concurrent = task.gc_knowledge_vectors(str(A))
            assert concurrent["digest"] == first["digest"] and concurrent["submitted"] == 0
        after = task.gc_knowledge_vectors(str(A))
        assert after["status"] == "dry_run" and after["candidates"] == after["submitted"] == 0
        assert after["digest"] is None
        index.delete_gc_points.assert_not_called()
    finally:
        worker.shutdown()
