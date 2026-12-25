"""Local synthetic trials. Only the worker supplies the private storage root."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash

if TYPE_CHECKING:
    from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity

# Select the expected marker from the authorized environment, never from the file.
_STORE_TABLES = {
    "refund_synthetic": ("refund_scope", {"orders", "refunds"}),
    "education_synthetic": ("enrollment_scope", {"courses", "enrollments"}),
    "research_synthetic": ("research_scope", {"licenses", "grants"}),
}


def _validate_environment(environment_ref: str) -> None:
    if type(environment_ref) is not str or environment_ref not in _STORE_TABLES:
        raise ValueError("Invalid trial environment reference")


def trial_scope(
    identity: CaseExecutionIdentity, *, experiment_id: UUID, environment_ref: str
) -> str:
    """A lease change must recover the original world, even across processes."""
    # The lifecycle itself imports the environment registry.
    from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity

    if not isinstance(identity, CaseExecutionIdentity) or not isinstance(experiment_id, UUID):
        raise TypeError("Expected a case execution identity and experiment UUID")
    _validate_environment(environment_ref)
    return canonical_json_hash(
        {
            "version": "trial-scope-v1",
            "workspace_id": str(identity.workspace_id),
            "run_id": str(identity.run_id),
            "experiment_id": str(experiment_id),
            "case_id": str(identity.case_id),
            "item_id": str(identity.item_id),
            "variant_id": str(identity.variant_id),
            "repetition_index": identity.repetition_index,
            "environment_ref": environment_ref,
        }
    )


def _private(info: os.stat_result) -> None:
    # Windows inherits the trusted root's ACL. POSIX mode bits are enforceable here.
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError("Trial storage must be private to the current user")


def _linked(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _prepare_root(root: Path) -> None:
    if not isinstance(root, Path) or not root.is_absolute() or not root.name or ".." in root.parts:
        raise ValueError("Expected an absolute trial directory")
    if os.name == "nt":
        import ctypes

        if (
            not re.fullmatch("[A-Za-z]:", root.drive)
            or any(
                ":" in p or p.endswith((" ", ".")) or Path(p).is_reserved() for p in root.parts[1:]
            )
            or ctypes.windll.kernel32.GetDriveTypeW(root.anchor) != 3  # DRIVE_FIXED
        ):
            raise ValueError("Expected a local trial directory")
    elif root.anchor != "/":
        raise ValueError("Invalid trial root")

    for directory in (*reversed(root.parents), root):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Invalid trial directory")
        if directory == root:
            _private(info)


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Invalid trial database file")
    _private(info)
    return info


def _check_binding(path: Path, scope: str, environment_ref: str) -> None:
    """Reject foreign, partially initialized or ambiguously marked databases."""
    marker, required = _STORE_TABLES[environment_ref]
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {
                name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if {name for name in tables if name.lower().endswith("_scope")} != {marker}:
                raise ValueError("Invalid trial database marker")
            if not required <= tables:
                raise ValueError("Incomplete trial database")
            if db.execute(f'SELECT scope FROM "{marker}" LIMIT 2').fetchall() != [(scope,)]:
                raise ValueError("Trial database scope mismatch")
    except sqlite3.DatabaseError as exc:
        raise ValueError("Cannot verify trial database binding") from exc


def trial_database(root: Path, scope: str, *, environment_ref: str = "refund_synthetic") -> Path:
    """Create or verify a scoped SQLite file. Keep root private for the path's lifetime.

    Recompute scope from the authorized execution and pass the same environment
    on every access. Only the store's first seed binds an empty file.
    """
    if type(scope) is not str or not re.fullmatch("[0-9a-f]{64}", scope):
        raise ValueError("Invalid trial scope")
    _validate_environment(environment_ref)
    _prepare_root(root)
    path = root / f"{scope}.sqlite3"
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            _regular(path.with_name(path.name + suffix))
        except FileNotFoundError:
            pass
    try:
        info = _regular(path)
    except FileNotFoundError:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass  # Another worker won creation. Validate its file too.
        info = _regular(path)
    if info.st_size:
        _check_binding(path, scope, environment_ref)
    return path
