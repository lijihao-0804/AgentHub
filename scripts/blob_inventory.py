"""Read-only local Blob inventory. Run with a session-bound token on redirected stdin.

python -m scripts.blob_inventory --workspace UUID [--workspace UUID ...]

Set AGENTHUB_DATABASE_URL (PostgreSQL), AGENTHUB_BLOB_ROOT (absolute local
directory) and AGENTHUB_AUTH_JWT_SECRET explicitly. No .env files are loaded.
Require administrative access to each workspace. Only document metadata and
the caller's own Run directories are examined. For a dedicated installation
with ALL its workspaces listed, --include-unassigned adds separate root-level
counts of temporary files and keys absent from the revision inventory.

Age is mtime, not expiry. Files may still be uploading. No scan of checkpoint
or archive contents is made. No bucket is evidence that deletion is safe.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import make_url

from packages.control_plane.rbac import WORKSPACE_ADMIN, resolve_permissions
from packages.control_plane.repositories import SqlAlchemyAuthSessionRepository
from packages.core.auth.security import decode_access_token
from packages.core.config.settings import DEFAULT_AUTH_JWT_SECRET, EXAMPLE_AUTH_JWT_SECRET, Settings
from packages.core.database import create_database

_READ = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_TABLES = (
    "users",
    "auth_sessions",
    "organization_memberships",
    "workspace_memberships",
    "workspaces",
    "document_revisions",
    "agent_runs",
)
_VISIBLE = text(
    "SELECT current_setting('transaction_read_only') = 'on' AND "
    + " AND ".join(
        f"(NOT row_security_active('{name}') AND has_table_privilege('{name}', 'SELECT'))"
        for name in _TABLES
    )
)
_ACCESS = text("""
    SELECT o.role, m.role FROM workspaces w
      JOIN organization_memberships o ON o.organization_id=w.organization_id
      JOIN users u ON u.id=o.user_id AND u.is_active
      LEFT JOIN workspace_memberships m ON m.workspace_id=w.id
        AND m.user_id=u.id AND m.organization_id=w.organization_id
     WHERE w.id=:ws AND u.id=:actor
""")
_DOCS = text("""
    SELECT blob_key,file_size,lifecycle_status,ingestion_status FROM document_revisions
    WHERE workspace_id=:ws LIMIT :cap
""")
_RUNS = text("""
    SELECT id, status FROM agent_runs
    WHERE workspace_id=:ws AND created_by=:actor LIMIT :cap
""")
_LIMIT = 250_000
_DOCUMENT = re.compile("[a-f0-9]{32}")
_ARTIFACT = re.compile("[a-f0-9]{64}")


@dataclass(frozen=True)
class _Scope:
    actor: UUID
    family: UUID
    workspaces: tuple[UUID, ...]
    include_unassigned: bool


async def _authorize(session, scope: _Scope) -> None:
    await session.execute(_READ)
    if not scope.workspaces or len(set(scope.workspaces)) != len(scope.workspaces):
        raise PermissionError
    if await session.scalar(_VISIBLE) is not True:
        raise PermissionError
    if not await SqlAlchemyAuthSessionRepository(session).is_family_active(
        scope.actor, scope.family, datetime.now(UTC)
    ):
        raise PermissionError
    for ws in scope.workspaces:
        rows = await session.execute(_ACCESS, {"actor": scope.actor, "ws": ws})
        roles = rows.one_or_none()
        if not roles or WORKSPACE_ADMIN not in resolve_permissions(*roles):
            raise PermissionError
    # Every requested workspace has already been verified. Never query the
    # revision or Run rows of any unrequested workspace, even to find orphans.
    if scope.include_unassigned and await session.scalar(
        text("SELECT count(*) FROM workspaces")
    ) != len(scope.workspaces):
        raise PermissionError


async def _references(session, scope: _Scope):
    result = {}
    left = _LIMIT
    for ws in scope.workspaces:
        docs = (await session.execute(_DOCS, {"ws": ws, "cap": left + 1})).all()
        left -= len(docs)
        if left < 0:
            raise ValueError
        runs = (
            await session.execute(_RUNS, {"ws": ws, "actor": scope.actor, "cap": left + 1})
        ).all()
        left -= len(runs)
        if left < 0:
            raise ValueError
        result[ws] = (docs, runs)
    return result


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError
    return info


def _check_root(root: Path) -> None:
    if (
        not root.is_absolute()
        or not root.name
        or ".." in root.parts
        or str(root).startswith(("//", "\\\\"))
    ):
        raise ValueError
    for parent in reversed(root.parents):
        _directory(parent)
    _directory(root)


def _entries(folder: Path):
    """List names and lstat only. Never open a Blob or follow a child link."""
    before = _directory(folder)
    if os.name == "posix":
        # Open each component relative to its already checked parent.
        fd = os.open(folder.anchor, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in folder.parts[1:]:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            if not os.path.samestat(before, os.fstat(fd)):
                raise OSError
            with os.scandir(fd) as entries:
                for entry in entries:
                    yield entry.name, entry.stat(follow_symlinks=False)
        finally:
            os.close(fd)
    else:
        with os.scandir(folder) as entries:
            for entry in entries:
                yield entry.name, (folder / entry.name).lstat()
        if not os.path.samestat(before, _directory(folder)):
            raise OSError


def _count(buckets, label, info=None):
    group = buckets.setdefault(label, {"count": 0, "bytes": 0})
    group["count"] += 1
    if info is not None:
        group["bytes"] += info.st_size


def _regular(info):
    return not _linked(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _scan(root, references, *, include_unassigned, older_hours):
    _check_root(root)
    cutoff = time.time() - older_hours * 3600
    reports = {}
    known = set()
    shared = {}
    for ws, (documents, runs) in references.items():
        docs, artifacts = {}, {}
        reports[str(ws)] = {"documents": docs, "own_run_artifacts": artifacts}
        for key, size, lifecycle, ingestion in documents:
            if key in known:
                raise ValueError
            known.add(key)
            if not _DOCUMENT.fullmatch(key):
                _count(docs, "unsupported_key")
                continue
            try:
                info = (root / key).lstat()
            except FileNotFoundError:
                _count(docs, "missing")
                continue
            if not _regular(info):
                _count(docs, "skipped_link_or_special")
                continue
            if info.st_size != size:
                label = "size_mismatch"
            elif ingestion in ("PENDING", "PROCESSING"):
                label = "ingesting"
            elif ingestion == "FAILED":
                label = "failed_ingestion"
            else:
                label = "active" if lifecycle == "ACTIVE" else "historical"
            _count(docs, label, info)

        base = root / "tool-results" / "v1" / ws.hex
        for run, status in runs:
            folder = base / UUID(str(run)).hex
            try:
                for parent in (root / "tool-results", base.parent, base, folder):
                    _directory(parent)
            except FileNotFoundError:
                continue  # A Run need not offload any tool output.
            except NotADirectoryError:
                _count(artifacts, "skipped_namespace")
                continue
            for name, info in _entries(folder):
                if not _ARTIFACT.fullmatch(name) or not _regular(info):
                    _count(artifacts, "skipped_entry")
                    continue
                finished = status in ("SUCCEEDED", "FAILED", "CANCELLED")
                _count(artifacts, "terminal_run" if finished else "open_run", info)

    if include_unassigned:
        for name, info in _entries(root):
            if name in known or name == "tool-results":
                continue
            if not _regular(info):
                _count(shared, "skipped_entry")
                continue
            if name.startswith(".upload-"):
                category = "possibly_uploading"
            elif _DOCUMENT.fullmatch(name):
                category = "no_revision_at_snapshot"
            else:
                _count(shared, "unsupported_name")
                continue
            age = "older" if info.st_mtime < cutoff else "recent"
            _count(shared, category + "_" + age, info)
    return dict(
        schema="blob.inventory.v1",
        workspaces=reports,
        unassigned=shared if include_unassigned else None,
        older_hours=older_hours,
        all_references_proven=False,
        cleanup_allowed=False,
    )


async def _inventory(factory, root, scope, older_hours):
    async with factory.begin() as session:
        await _authorize(session, scope)
        refs = await _references(session, scope)
    # No DB connection is held during filesystem work.
    report = await asyncio.to_thread(
        _scan, root, refs, include_unassigned=scope.include_unassigned, older_hours=older_hours
    )
    async with factory.begin() as session:
        await _authorize(session, scope)
    return report


async def _run(args, token):
    settings = Settings(_env_file=None)
    if (
        not all(
            os.environ.get("AGENTHUB_" + key)
            for key in ("DATABASE_URL", "BLOB_ROOT", "AUTH_JWT_SECRET")
        )
        or make_url(settings.database_url).get_backend_name() != "postgresql"
        or settings.auth_jwt_secret in {DEFAULT_AUTH_JWT_SECRET, EXAMPLE_AUTH_JWT_SECRET}
        or settings.workspace_rls_enabled
        or args.older_hours < 1
        or args.older_hours > 87600
    ):
        raise ValueError
    claims = decode_access_token(token, settings)
    scope = _Scope(
        UUID(str(claims["sub"])),
        UUID(str(claims["fid"])),
        tuple(args.workspace),
        args.include_unassigned,
    )
    engine, factory = create_database(settings.database_url, settings=settings)
    try:
        report = await _inventory(factory, Path(settings.blob_root), scope, args.older_hours)
        decode_access_token(token, settings)
        return report
    finally:
        await engine.dispose()


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo an invalid argument, e.g. a misplaced credential or path.
        raise ValueError


def main() -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", type=UUID, action="append", required=True)
    parser.add_argument("--include-unassigned", action="store_true")
    parser.add_argument("--older-hours", type=int, default=24)
    try:
        args = parser.parse_args()
        if sys.stdin.isatty():
            raise ValueError
        report = asyncio.run(_run(args, sys.stdin.readline(16384).strip()))
    except Exception:
        print(
            "Blob inventory unavailable. Check configuration, permissions and visibility.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
