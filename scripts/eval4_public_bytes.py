"""Bounded local reads for pinned public editions. Parsing stays with each reader."""

import hashlib
import os
import stat
from pathlib import Path


def _open_local(path, flags):
    # Do not follow a substituted symlink or wait on a substituted FIFO on POSIX.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _snapshot(info: os.stat_result, limit: int) -> tuple[int, int, int, int]:
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError("Invalid public input")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def read_public_bytes(
    root: Path, filename: str, *, limit: int, sha256: str, mismatch: str
) -> bytes:
    """Read one direct child of the supplied directory, checking the same bytes we return."""
    if Path(filename).name != filename or Path(filename).suffix != ".jsonl":
        raise ValueError("Invalid public input")
    path = root / filename
    try:
        before = path.lstat()
        expected = _snapshot(before, limit)
        with open(path, "rb", opener=_open_local) as stream:
            if _snapshot(os.fstat(stream.fileno()), limit) != expected:
                raise ValueError("Invalid public input")
            data = stream.read(before.st_size + 1)
            if (
                len(data) != before.st_size
                or _snapshot(os.fstat(stream.fileno()), limit) != expected
            ):
                raise ValueError("Invalid public input")
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(mismatch)
        if _snapshot(path.lstat(), limit) != expected:
            raise ValueError("Invalid public input")
    except OSError:
        raise ValueError("Invalid public input") from None
    return data
