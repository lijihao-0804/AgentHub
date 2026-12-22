"""Bounded offline voice reports. Only the administrator writes this local store.

The digest covers the workspace and the entire aggregate. It checks integrity,
not the identity of a writer with permission to replace the store.
"""

import hashlib
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json
from packages.core.canonical.json_parse import load_unique_json
from packages.evaluation.voice_benchmark import benchmark_gate
from packages.evaluation.voice_transcription import _MAX_CHARS

_ENV = "AGENTHUB_VOICE_EVALUATION_DIR"
_MAX_BYTES = 4096
_MAX_ENTRIES = 128
_LATEST = 12
_PENDING = ".publishing"
# Windows can report EACCES instead of EEXIST when another thread removes
# the exclusive staging file. Keep the filesystem lock for other processes.
_WRITERS = tuple(Lock() for _ in range(32))
_NAME = re.compile(r"[0-9a-f]{64}\.json")
_HASHES = {"profile_hash", "dataset_hash", "evaluator_hash", "seal_id"}
_IDS = {"agent_version_id", "experiment_id"}
_GRADES = {"passed", "failed", "uncertain", "errors"}
_COUNTS = _GRADES | {"total", "technical_total", "technical_passed", "route_correct"}
_FIELDS = _HASHES | _IDS | _COUNTS | {"build", "confusion", "asr", "tts", "gate", "reasons"}
_SPEECH = {"pairs", "errors", "chars", "terms", "term_hits", "number_changed", "negation_changed"}
_REASONS = {
    "sample",
    "coverage",
    "failure",
    "latency",
    "unknown",
    "uncertain",
    "accuracy",
    "route",
    "transcript",
    "fidelity",
}


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("Invalid voice benchmark")


def _fields(obj: object, keys: set[str]) -> None:
    _require(
        type(obj) is dict
        and len(obj) == len(keys)
        and all(type(key) is str for key in obj)
        and obj.keys() == keys
    )


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**31


def _speech(row: dict, total: int) -> None:
    _fields(row, _SPEECH)
    _require(all(_count(v) for v in row.values()))
    pairs = row["pairs"]
    # score_transcript aligns nonempty pairs of at most 2048 chars per side.
    # Insertions can make the edit count larger than the reference length.
    _require(pairs <= total and pairs <= row["chars"] <= _MAX_CHARS * pairs)
    _require(row["term_hits"] <= row["terms"] <= row["chars"])
    _require(row["errors"] <= _MAX_CHARS * pairs)
    _require(max(row["number_changed"], row["negation_changed"]) <= pairs)


def _validate(row: dict) -> None:
    _fields(row, _FIELDS)
    for key in _IDS:
        value = row[key]
        _require(type(value) is str and len(value) == 36)
        try:
            identifier = UUID(value)
        except ValueError:
            raise ValueError("Invalid voice benchmark identifier") from None
        _require(identifier.int != 0 and str(identifier) == value)
    for key in _HASHES | {"build"}:
        value = row[key]
        _require(type(value) is str and len(value) == (40 if key == "build" else 64))
        _require(re.fullmatch("[0-9a-f]+", value) is not None)
    _require(all(_count(row[key]) for key in _COUNTS))
    total = row["total"]
    _require(total > 0 and sum(row[key] for key in _GRADES) == total)
    _require(row["technical_passed"] <= min(row["passed"], row["technical_total"]))
    _require(row["technical_total"] - row["technical_passed"] <= total - row["passed"])
    matrix = row["confusion"]
    _require(type(matrix) is list and len(matrix) == 3)
    for cells in matrix:
        _require(type(cells) is list and len(cells) == 4 and all(map(_count, cells)))
    _require(sum(map(sum, matrix)) == total)
    _require(sum(matrix[0]) == row["technical_total"])
    _require(sum(matrix[i][i] for i in range(3)) == row["route_correct"])
    _speech(row["asr"], total)
    _speech(row["tts"], total)
    _require(type(row["gate"]) is str and row["gate"] in ("insufficient", "review", "within"))
    reasons = row["reasons"]
    _require(type(reasons) is list and len(reasons) <= len(_REASONS))
    _require(all(type(r) is str and r in _REASONS for r in reasons))
    _require(len(set(reasons)) == len(reasons))
    _require((row["gate"], reasons) == benchmark_gate(row))


def _encode(workspace_id: UUID, row: dict) -> bytes:
    _validate(row)
    data = canonical_json({"workspace_id": str(workspace_id), "report": row}).encode("utf-8")
    _require(len(data) <= _MAX_BYTES)
    return data


def _plain(info: os.stat_result) -> bool:
    return not (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@dataclass(frozen=True)
class _Directory:
    path: Path
    fd: int | None

    def entry(self, name: str) -> Path:
        return self.path / name if self.fd is None else Path(name)


@contextmanager
def _directory(workspace_id: UUID, *, create: bool = False) -> Iterator[_Directory]:
    _require(type(workspace_id) is UUID)
    root = Path(os.environ.get(_ENV, ""))
    _require(root.is_absolute() and ".." not in root.parts)
    if os.name == "nt":
        _require(re.fullmatch("[a-zA-Z]:", root.drive) is not None)
    target = root / str(workspace_id)
    # Require the configured root to exist. Walk every parent without following
    # links. On POSIX keep directory-relative operations pinned to the opened inode.
    fd = None
    try:
        for part in (*reversed(target.parents), target):
            name = part if fd is None else part.name
            if create and part == target:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            _require(_plain(info) and stat.S_ISDIR(info.st_mode))
            if os.name != "nt":
                prior = fd
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=prior)
                if prior is not None:
                    os.close(prior)
        yield _Directory(target, fd)
    finally:
        if fd is not None:
            os.close(fd)


def _read_one(directory: _Directory, name: str, workspace_id: UUID) -> tuple[int, str, dict]:
    path = directory.entry(name)
    info = os.stat(path, dir_fd=directory.fd, follow_symlinks=False)
    _require(_plain(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    _require(0 < info.st_size <= _MAX_BYTES)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, dir_fd=directory.fd), "rb") as stream:
        opened = os.fstat(stream.fileno())
        _require(os.path.samestat(info, opened) and opened.st_nlink == 1)
        data = stream.read(_MAX_BYTES + 1)
    _require(len(data) == info.st_size and hashlib.sha256(data).hexdigest() + ".json" == name)
    envelope = load_unique_json(data.decode("utf-8"))
    _fields(envelope, {"workspace_id", "report"})
    _require(envelope["workspace_id"] == str(workspace_id))
    row = envelope["report"]
    _require(_encode(workspace_id, row) == data)
    return info.st_mtime_ns, name, row


def _scan(
    directory: _Directory, workspace_id: UUID, *, writing: bool = False
) -> list[tuple[int, str, dict]]:
    rows = []
    count = 0
    with os.scandir(directory.fd if directory.fd is not None else directory.path) as files:
        for entry in files:
            if entry.name == _PENDING:
                continue
            count += 1
            _require(count < _MAX_ENTRIES if writing else count <= _MAX_ENTRIES)
            if not _NAME.fullmatch(entry.name):
                continue
            try:
                rows.append(_read_one(directory, entry.name, workspace_id))
            except (OSError, ValueError, RecursionError):
                if writing:
                    raise ValueError("Invalid existing voice benchmark") from None
    return rows


def read_benchmarks(workspace_id: UUID) -> list[dict]:
    """Return newest reports, excluding both sides of conflicting exposure records."""
    try:
        with _directory(workspace_id) as directory:
            rows = _scan(directory, workspace_id)
    except (OSError, ValueError):
        return []
    experiments = Counter(row["experiment_id"] for _, _, row in rows)
    seals = Counter(row["seal_id"] for _, _, row in rows)
    return [
        row
        for _, _, row in sorted(rows, reverse=True)
        if experiments[row["experiment_id"]] == seals[row["seal_id"]] == 1
    ][:_LATEST]


def publish_benchmark(workspace_id: UUID, row: dict) -> Path:
    """Publish once. The exclusive staging file serializes writers in this workspace."""
    _require(type(workspace_id) is UUID)
    data = _encode(workspace_id, row)
    # Use the frozen bytes for the uniqueness check, even if the caller reuses its dict.
    row = load_unique_json(data.decode("utf-8"))["report"]
    name = hashlib.sha256(data).hexdigest() + ".json"
    with (
        _WRITERS[workspace_id.int % len(_WRITERS)],
        _directory(workspace_id, create=True) as directory,
    ):
        staging = directory.entry(_PENDING)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(staging, flags, 0o600, dir_fd=directory.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                for _, _, old in _scan(directory, workspace_id, writing=True):
                    if (
                        old["experiment_id"] == row["experiment_id"]
                        or old["seal_id"] == row["seal_id"]
                    ):
                        raise FileExistsError("Voice benchmark already published")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Unlike replace(), a hard link cannot silently overwrite an existing file.
            os.link(
                staging,
                directory.entry(name),
                src_dir_fd=directory.fd,
                dst_dir_fd=directory.fd,
                follow_symlinks=False,
            )
        finally:
            os.unlink(staging, dir_fd=directory.fd)
        return directory.path / name
