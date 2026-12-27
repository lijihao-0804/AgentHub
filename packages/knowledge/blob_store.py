"""Provider-neutral blob storage contract and local filesystem adapter."""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO, Protocol

# Blocking file writes are batched and pushed to a worker thread, so a
# near-maximum upload cannot stall the API's event loop.
_WRITE_FLUSH_BYTES = 1024 * 1024


class BlobStoreError(ValueError):
    """Raised when a blob key or local storage operation is unsafe."""


@dataclass(frozen=True)
class StoredBlob:
    blob_key: str
    size_bytes: int


class BlobStore(Protocol):
    async def put(self, blob_key: str, chunks: AsyncIterable[bytes]) -> StoredBlob: ...

    def read(self, blob_key: str) -> AsyncIterator[bytes]: ...

    async def delete(self, blob_key: str) -> None: ...


class LocalBlobStore:
    """Atomic, root-confined local blob storage for API and worker sharing."""

    def __init__(self, root: str | Path, *, read_chunk_size: int = 1024 * 1024) -> None:
        self.root = Path(root).expanduser().resolve()
        self.read_chunk_size = read_chunk_size

    def _path_for(self, blob_key: str) -> Path:
        if not blob_key or "\x00" in blob_key:
            raise BlobStoreError("BLOB_KEY_INVALID")
        posix_key = PurePosixPath(blob_key)
        windows_key = PureWindowsPath(blob_key)
        if (
            posix_key.is_absolute()
            or windows_key.is_absolute()
            or bool(windows_key.drive)
            # The same key must name an ordinary file on both sides of a
            # Windows/Linux share. Reject aliases before pathlib folds them.
            or any(
                not part
                or part.endswith((" ", "."))
                or PureWindowsPath(part).is_reserved()
                or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
                for part in blob_key.split("/")
            )
            or "\\" in blob_key
        ):
            raise BlobStoreError("BLOB_KEY_INVALID")

        candidate = self.root / Path(*posix_key.parts)
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise BlobStoreError("BLOB_KEY_INVALID") from exc
        # Resolving first would silently follow links into a sibling Run.
        try:
            resolved = candidate.resolve(strict=False)
        except RuntimeError as exc:  # Symlink loop on Python 3.12
            raise BlobStoreError("BLOB_KEY_INVALID") from exc
        if candidate == self.root or resolved != candidate:
            raise BlobStoreError("BLOB_KEY_INVALID")
        return candidate

    async def put(self, blob_key: str, chunks: AsyncIterable[bytes]) -> StoredBlob:
        destination = self._path_for(blob_key)
        self.root.mkdir(parents=True, exist_ok=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        size_bytes = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.root, prefix=".upload-", delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                buffer = bytearray()
                async for chunk in chunks:
                    if not chunk:
                        continue
                    buffer.extend(chunk)
                    size_bytes += len(chunk)
                    if len(buffer) >= _WRITE_FLUSH_BYTES:
                        await asyncio.to_thread(temporary.write, bytes(buffer))
                        buffer.clear()
                if buffer:
                    await asyncio.to_thread(temporary.write, bytes(buffer))
                await asyncio.to_thread(temporary.flush)
                await asyncio.to_thread(os.fsync, temporary.fileno())
            os.replace(temporary_path, destination)
            temporary_path = None
            return StoredBlob(blob_key=blob_key, size_bytes=size_bytes)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    async def delete(self, blob_key: str) -> None:
        path = self._path_for(blob_key)
        if path.exists():
            path.unlink()

    def open_reader(self, blob_key: str) -> BinaryIO:
        """Blocking adapter for the parser thread. Never pass an unchecked path."""
        try:
            return self._path_for(blob_key).open("rb")
        except FileNotFoundError as exc:
            raise BlobStoreError("BLOB_NOT_FOUND") from exc

    async def _read(self, blob_key: str) -> AsyncIterator[bytes]:
        source = await asyncio.to_thread(self.open_reader, blob_key)
        try:
            while chunk := await asyncio.to_thread(source.read, self.read_chunk_size):
                yield chunk
        finally:
            await asyncio.to_thread(source.close)

    def read(self, blob_key: str) -> AsyncIterator[bytes]:
        return self._read(blob_key)
