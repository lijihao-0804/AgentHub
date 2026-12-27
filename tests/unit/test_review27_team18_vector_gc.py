"""Exercise the registered GC task and real role dispatcher against synthetic sessions."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.worker.tasks import vector_gc as task
from apps.worker.workspace_rls import WorkerRoles
from packages.core.workspace_rls import PROTECTED_TABLES, checkpoint_workspace
from packages.knowledge import vector_gc_postgres as sql
from packages.knowledge.vector_gc import VectorPage, collect_page
from tests.unit.test_review27_team4_vector_gc import point, preview

__all__ = ["preview"]


@pytest.fixture
def routed(monkeypatch, preview):
    ws = preview.workspace
    control = AsyncMock(spec=AsyncSession)
    control.execute.return_value = Mock()
    owner = control.execute.return_value.scalar_one_or_none
    owner.return_value = ws

    @asynccontextmanager
    async def lookup():
        preview.events.append("lookup")
        yield control
        preview.events.append("verified")

    roles = WorkerRoles.__new__(WorkerRoles)
    roles.control, roles.maintenance = lookup, preview.factory
    settings = SimpleNamespace(workspace_rls_enabled=True, redis_url="unused")
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({str(ws): "dry_run"}))
    monkeypatch.setattr(task, "get_settings", lambda: settings)
    monkeypatch.setattr(task, "_index", lambda settings: preview.index)
    monkeypatch.setattr(
        task, "run_in_worker_runtime", lambda op, settings: asyncio.run(roles.run(op, None))
    )
    preview.session.scalar.return_value = True
    claim = Mock(side_effect=lambda *a: preview.events.append("claim") or True)
    monkeypatch.setattr(task, "_claim_preview", claim)
    dispatch = Mock()
    monkeypatch.setattr(task.gc_knowledge_vectors, "apply_async", dispatch)
    return SimpleNamespace(
        roles=roles, owner=owner, control=control, ws=str(ws), claim=claim, dispatch=dispatch
    )


def test_registered_task_uses_two_short_scopes_and_server_selected_workspace(routed, preview):
    report = task.gc_knowledge_vectors(routed.ws, offset=12)
    assert report["status"] == "dry_run" and report["submitted"] == 0
    assert report["candidates"] == 1 and report["digest"] and not report["apply_enabled"]
    assert preview.events == [
        "lookup",
        "verified",
        "begin",
        "end",
        "claim",
        "scroll",
        "begin",
        "end",
    ]
    lookup, params = routed.control.execute.await_args.args
    assert "FROM workspaces WHERE id" in str(lookup) and params == {"id": preview.workspace}
    check, preflight = preview.session.scalar.await_args.args
    page, scan = preview.session.execute.await_args.args
    assert sql._WORKER_VISIBLE in str(check) and sql._WORKER_VISIBLE in str(page)
    assert preflight == {k: v for k, v in scan.items() if k != "page"}
    assert scan["ws"] == preview.workspace
    assert set(scan["guarded"]) == set(sql._FENCED) - {"workspaces"} <= set(PROTECTED_TABLES)
    assert "NOT row_security_active('workspaces')" in str(check)
    assert "agenthub_worker" in str(check) and "session_user = current_user" in str(check)
    assert "ah_access" in str(check) and "ah_workspace" in str(check)
    assert "NOT p.polpermissive" in str(check) and "p.polcmd IN ('*','r')" in str(check)
    assert "LOCK TABLE" not in str(page) and "FOR UPDATE" not in str(page)
    for source in sql._HISTORY:
        assert f"FROM {source} h WHERE h.workspace_id = :ws" in str(page)
    assert checkpoint_workspace() is None
    routed.dispatch.assert_called_once_with(
        args=(routed.ws,), kwargs={"offset": 42}, countdown=5, expires=3600
    )
    preview.index.delete_gc_points.assert_not_called()


@pytest.mark.parametrize("owner", [None, uuid4()])
def test_control_lookup_must_match_before_any_external_access(routed, preview, owner):
    routed.owner.return_value = owner
    with pytest.raises(RuntimeError, match="ownership"):
        task.gc_knowledge_vectors(routed.ws)
    routed.claim.assert_not_called()
    preview.session.execute.assert_not_awaited()
    preview.index.gc_page.assert_not_called()
    routed.dispatch.assert_not_called()


def test_unconfigured_workspace_and_approval_are_not_dispatched(routed, preview, monkeypatch):
    assert task.gc_knowledge_vectors(str(uuid4())) == {"status": "disabled"}
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({routed.ws: "a" * 64}))
    assert task.gc_knowledge_vectors(routed.ws, approval="a" * 64)["status"] == "apply_disabled"
    assert not preview.events
    routed.dispatch.assert_not_called()


@pytest.mark.parametrize("mode", ["operation", "workspace", "offset"])
def test_role_dispatcher_only_accepts_the_bound_preview(monkeypatch, routed, preview, mode):
    operation = AsyncMock()
    substitute = {
        "operation": operation,
        "workspace": task.VectorPreview(uuid4(), 2),
        "offset": task.VectorPreview(preview.workspace, 3),
    }[mode]
    monkeypatch.setattr(
        task,
        "run_in_worker_runtime",
        lambda op, settings: asyncio.run(routed.roles.run(substitute, None)),
    )
    with pytest.raises(RuntimeError, match="configured vector preview"):
        task.gc_knowledge_vectors(routed.ws, offset=2)
    operation.assert_not_awaited()
    assert not preview.events


@pytest.mark.parametrize("phase", ["preflight", "permission", "after_scroll", "empty"])
def test_incomplete_visibility_blocks_receipts_and_pagination(routed, preview, phase):
    if phase == "preflight":
        preview.session.scalar.return_value = False
    elif phase == "permission":
        error = Exception()
        error.sqlstate = "42501"
        preview.session.scalar.side_effect = DBAPIError(None, None, error)
    else:
        if phase == "empty":
            preview.index.gc_page.side_effect = None
            preview.index.gc_page.return_value = VectorPage(0, (), 43)
        preview.session.execute.return_value.one.return_value = (False, [], [])
    result = task.gc_knowledge_vectors(routed.ws, offset=7)
    assert result["status"] == "incomplete_visibility" and not result.get("digest")
    assert result["submitted"] == 0 and not result.get("recovery")
    if phase in ("preflight", "permission"):
        routed.claim.assert_not_called()
        preview.index.gc_page.assert_not_called()
    else:
        assert result["next_offset"] == 7
        preview.index.gc_page.assert_called_once_with(preview.workspace, 7)
    routed.dispatch.assert_not_called()
    preview.index.delete_gc_points.assert_not_called()


@pytest.mark.asyncio
async def test_workspace_argument_alone_cannot_enable_worker_mode(preview):
    args = preview.factory, preview.index, preview.workspace
    assert (await collect_page(*args, verified_worker=True)).status == "incomplete_visibility"
    assert (
        await sql.worker_preview_status(preview.session, preview.workspace)
        == "incomplete_visibility"
    )
    assert not preview.events
    preview.session.execute.assert_not_awaited()
    preview.session.scalar.assert_not_awaited()


def test_failed_batch_receipts_do_not_contain_raw_revision_or_apply(routed, preview):
    rows = [point(preview.workspace) for _ in range(2)]
    preview.index.gc_page.side_effect = None
    preview.index.gc_page.return_value = VectorPage(2, tuple(rows), None)
    failed = [[r.document_revision_id, 1, i == 0] for i, r in enumerate(rows)]
    preview.session.execute.return_value.one.return_value = (True, [], failed)
    report = task.gc_knowledge_vectors(routed.ws)
    assert report["failed_ingestion_points"] == 2
    assert report["candidates"] == report["submitted"] == 0 and report["digest"] is None
    for record, row, action in zip(
        report["recovery"], rows, ["review_latest_retry", "retain_for_reconciliation"], strict=True
    ):
        assert record == {
            "revision_key": sql.recovery_key(preview.workspace, UUID(row.document_revision_id)),
            "observed_points": 1,
            "action": action,
        }
        assert row.document_revision_id not in json.dumps(report)
    routed.dispatch.assert_not_called()
    preview.index.delete_gc_points.assert_not_called()
