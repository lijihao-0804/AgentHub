"""Synthetic inventory only. No configured database or user files."""

import asyncio
import io
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine

from packages.agent_runtime.graph.tool_artifacts import RunToolArtifacts
from packages.core.auth.security import issue_access_token
from packages.knowledge.blob_store import LocalBlobStore
from packages.tools.contracts import ToolResult
from scripts import blob_inventory as audit


class _Database:
    """Execute the actual scoped SELECTs on SQLite. Emulate only PG session controls."""

    def __init__(self):
        self.engine = create_engine("sqlite://")
        self.actor, self.family, self.org, self.ws, self.run = [uuid4() for _ in range(5)]
        self.visible = True
        self.begins = 0
        self.active = False
        self.revoke = False
        self.reads = []
        self.key = uuid4().hex
        with self.engine.begin() as conn:
            sql = conn.exec_driver_sql
            for table in (
                "users(id,is_active)",
                "auth_sessions(id,user_id,family_id,revoked_at,expires_at)",
                "workspaces(id,organization_id)",
                "organization_memberships(organization_id,user_id,role)",
                "workspace_memberships(workspace_id,organization_id,user_id,role)",
                "document_revisions(workspace_id,blob_key,file_size,lifecycle_status,ingestion_status)",
                "agent_runs(id,workspace_id,created_by,status)",
            ):
                sql("CREATE TABLE " + table)
            sql("INSERT INTO users VALUES (?,1)", (self.actor.hex,))
            sql(
                "INSERT INTO auth_sessions VALUES (?,?,?,NULL,'2999-01-01')",
                (uuid4().hex, self.actor.hex, self.family.hex),
            )
            sql("INSERT INTO workspaces VALUES (?,?)", (self.ws.hex, self.org.hex))
            sql(
                "INSERT INTO organization_memberships VALUES (?,?,'OWNER')",
                (self.org.hex, self.actor.hex),
            )
            sql(
                "INSERT INTO document_revisions VALUES (?,?,4,'ACTIVE','READY')",
                (self.ws.hex, self.key),
            )
            sql(
                "INSERT INTO agent_runs VALUES (?,?,?,'SUCCEEDED')",
                (self.run.hex, self.ws.hex, self.actor.hex),
            )

    @asynccontextmanager
    async def begin(self):
        assert not self.active
        self.active = True
        self.begins += 1
        if self.begins == 2 and self.revoke:
            with self.engine.begin() as conn:
                conn.exec_driver_sql("UPDATE auth_sessions SET revoked_at='2025-01-01'")
        try:
            with self.engine.connect() as conn:
                self.conn = conn
                self.read_only = False
                yield self
        finally:
            self.active = False

    async def execute(self, statement, params=None):
        if statement is audit._READ:
            assert not self.read_only and "READ ONLY" in str(statement)
            self.read_only = True
            return
        assert self.read_only and str(statement).lstrip().startswith("SELECT")
        if statement is audit._DOCS or statement is audit._RUNS:
            self.reads.append(params["ws"])
        return self.conn.execute(
            statement,
            {
                key: value.hex if isinstance(value, UUID) else value
                for key, value in (params or {}).items()
            },
        )

    async def scalar(self, statement):
        assert self.read_only
        if statement is audit._VISIBLE:
            return self.visible
        return (await self.execute(statement)).scalar()

    def scope(self, *, all_roots=False):
        return audit._Scope(self.actor, self.family, (self.ws,), all_roots)


@pytest.fixture
def db():
    database = _Database()
    yield database
    database.engine.dispose()


@pytest.mark.asyncio
async def test_workspace_and_own_run_only_no_file_contents(db, tmp_path, monkeypatch):
    other, foreign_run, other_key = uuid4(), uuid4(), uuid4().hex
    with db.engine.begin() as c:
        c.exec_driver_sql("INSERT INTO workspaces VALUES (?,?)", (other.hex, uuid4().hex))
        c.exec_driver_sql(
            "INSERT INTO document_revisions VALUES (?,?,5,'ACTIVE','READY')", (other.hex, other_key)
        )
        c.exec_driver_sql(
            "INSERT INTO agent_runs VALUES (?,?,?,'SUCCEEDED')",
            (foreign_run.hex, db.ws.hex, uuid4().hex),
        )
    (tmp_path / db.key).write_bytes(b"only")
    (tmp_path / other_key).write_bytes(b"other")
    store = LocalBlobStore(tmp_path)
    for run in (db.run, foreign_run):
        await RunToolArtifacts(store, db.ws, run).stage(
            name="synthetic",
            result=ToolResult.success("plain sample"),
            config={"threshold_bytes": 0},
            budget=512,
            manifests={},
        )
    calls = []
    original = audit._entries

    def inspect(folder):
        assert not db.active
        calls.append(folder.name)
        yield from original(folder)

    monkeypatch.setattr(audit, "_entries", inspect)
    monkeypatch.setattr(Path, "open", Mock(side_effect=AssertionError("unexpected content read")))
    result = await audit._inventory(db, tmp_path, db.scope(), 24)
    assert db.begins == 2 and db.reads == [db.ws, db.ws]
    assert calls == [db.run.hex]
    assert list(result["workspaces"]) == [str(db.ws)]
    assert result["unassigned"] is None
    report = result["workspaces"][str(db.ws)]
    assert report["documents"] == {"active": {"count": 1, "bytes": 4}}
    assert report["own_run_artifacts"] == {"terminal_run": {"count": 1, "bytes": 12}}
    output = json.dumps(result)
    for value in (str(tmp_path), db.key, other_key, db.actor.hex, db.run.hex, "plain sample"):
        assert value not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition",
    ["inactive", "revoked", "developer", "rls", "more_workspaces", "late_revoke", "duplicate"],
)
async def test_authorize_before_scan_and_again_before_return(db, monkeypatch, tmp_path, condition):
    scope = db.scope(all_roots=True)
    with db.engine.begin() as c:
        if condition == "inactive":
            c.exec_driver_sql("UPDATE users SET is_active=0")
        if condition == "revoked":
            c.exec_driver_sql("UPDATE auth_sessions SET revoked_at='2025-01-01'")
        if condition == "developer":
            c.exec_driver_sql("UPDATE organization_memberships SET role='MEMBER'")
            c.exec_driver_sql(
                "INSERT INTO workspace_memberships VALUES (?,?,?,'DEVELOPER')",
                (db.ws.hex, db.org.hex, db.actor.hex),
            )
        if condition == "rls":
            db.visible = False
        if condition == "more_workspaces":
            c.exec_driver_sql("INSERT INTO workspaces VALUES (?,?)", (uuid4().hex, uuid4().hex))
        if condition == "late_revoke":
            db.revoke = True
        if condition == "duplicate":
            scope = audit._Scope(db.actor, db.family, (db.ws, db.ws), True)
    scan = Mock(return_value={"not_released": True})
    monkeypatch.setattr(audit, "_scan", scan)
    with pytest.raises(PermissionError):
        await audit._inventory(db, tmp_path, scope, 24)
    if condition == "late_revoke":
        scan.assert_called_once()
        assert db.begins == 2
    else:
        scan.assert_not_called()
        assert not db.reads


@pytest.mark.asyncio
async def test_complete_workspace_set_separates_unattributed_and_historical(db, tmp_path):
    ws2 = uuid4()
    protected, missing, bad_size, pending, failed = [uuid4().hex for _ in range(5)]
    with db.engine.begin() as c:
        c.exec_driver_sql("INSERT INTO workspaces VALUES (?,?)", (ws2.hex, db.org.hex))
        c.exec_driver_sql(
            "INSERT INTO document_revisions VALUES (?,?,?,?,?)",
            [
                (ws2.hex, protected, 4, "RETIRED", "READY"),
                (ws2.hex, missing, 4, "ACTIVE", "READY"),
                (ws2.hex, bad_size, 9, "ACTIVE", "READY"),
                (ws2.hex, pending, 4, "ACTIVE", "PENDING"),
                (ws2.hex, failed, 4, "ACTIVE", "FAILED"),
                (ws2.hex, "benchmark/local", 4, "ACTIVE", "READY"),
            ],
        )
    unmatched = uuid4().hex
    for key in (
        db.key,
        protected,
        bad_size,
        pending,
        failed,
        unmatched,
        ".upload-recent",
        ".upload-older",
    ):
        (tmp_path / key).write_bytes(b"body")
    for key in (protected, unmatched, ".upload-older"):
        os.utime(tmp_path / key, (1000000000, 1000000000))
    before = {f.name: f.stat().st_mtime_ns for f in tmp_path.iterdir()}
    scope = audit._Scope(db.actor, db.family, (db.ws, ws2), True)
    result = await audit._inventory(db, tmp_path, scope, 24)
    assert result["cleanup_allowed"] is result["all_references_proven"] is False
    assert set(result["workspaces"][str(ws2)]["documents"]) == {
        "historical",
        "missing",
        "size_mismatch",
        "ingesting",
        "failed_ingestion",
        "unsupported_key",
    }
    assert result["unassigned"] == {
        k: {"bytes": 4, "count": 1}
        for k in (
            "no_revision_at_snapshot_older",
            "possibly_uploading_recent",
            "possibly_uploading_older",
        )
    }
    assert before == {f.name: f.stat().st_mtime_ns for f in tmp_path.iterdir()}


def test_reparse_and_link_markers_skip_entire_namespace(tmp_path, monkeypatch):
    ws, run, key = uuid4(), uuid4(), uuid4().hex
    (tmp_path / key).touch()
    (tmp_path / "tool-results").mkdir()
    real = Path.lstat

    def metadata(path):
        if path.name == key:
            return NS(st_mode=stat.S_IFLNK)
        if path.name == "tool-results":
            return NS(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return real(path)

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(audit, "_entries", Mock(side_effect=AssertionError("followed link")))
    output = audit._scan(
        tmp_path,
        {ws: ([(key, 0, "ACTIVE", "READY")], [(run, "RUNNING")])},
        include_unassigned=False,
        older_hours=24,
    )
    report = output["workspaces"][str(ws)]
    assert report["documents"]["skipped_link_or_special"]["count"] == 1
    assert report["own_run_artifacts"]["skipped_namespace"]["count"] == 1
    with pytest.raises(NotADirectoryError):
        audit._check_root(tmp_path / "tool-results")


def test_session_bound_cli_no_paths_or_secrets(db, tmp_path, monkeypatch, capsys):
    settings = NS(
        auth_jwt_secret=uuid4().hex + uuid4().hex,
        auth_access_token_ttl_seconds=900,
        workspace_rls_enabled=False,
        blob_root=str(tmp_path),
        database_url="postgresql+asyncpg://local.invalid/test",
    )
    for key in ("database_url", "auth_jwt_secret", "blob_root"):
        monkeypatch.setenv("AGENTHUB_" + key.upper(), getattr(settings, key))
    token = issue_access_token(db.actor, settings, family_id=db.family)
    monkeypatch.setattr(audit, "Settings", lambda _env_file: settings)
    engine = NS(dispose=AsyncMock())
    monkeypatch.setattr(audit, "create_database", lambda *a, **kw: (engine, db))
    monkeypatch.setattr(sys, "stdin", io.StringIO(token))
    monkeypatch.setattr(sys, "argv", ["blob_inventory", "--workspace", str(db.ws)])
    assert audit.main() == 0
    output = capsys.readouterr()
    assert not json.loads(output.out)["cleanup_allowed"] and not output.err
    assert token not in output.out and str(tmp_path) not in output.out
    engine.dispose.assert_awaited_once()
    monkeypatch.setattr(
        sys, "argv", ["blob_inventory", "--workspace", str(db.ws), "--apply", str(tmp_path)]
    )
    assert audit.main() == 1
    output = capsys.readouterr()
    assert not output.out and str(tmp_path) not in output.err


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["interrupted", "cancelled", "replace", "flush"])
async def test_writer_cleans_its_own_temporary_file_only(tmp_path, monkeypatch, failure):
    store = LocalBlobStore(tmp_path)
    key = uuid4().hex
    (tmp_path / key).write_bytes(b"previous")
    (tmp_path / ".upload-parallel").write_bytes(b"parallel")

    async def chunks():
        yield b"local"
        if failure == "interrupted":
            raise OSError
        if failure == "cancelled":
            raise asyncio.CancelledError

    if failure in {"replace", "flush"}:
        monkeypatch.setattr(
            os, "replace" if failure == "replace" else "fsync", Mock(side_effect=OSError)
        )
    with pytest.raises(asyncio.CancelledError if failure == "cancelled" else OSError):
        await store.put(key, chunks())
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == {
        key: b"previous",
        ".upload-parallel": b"parallel",
    }
