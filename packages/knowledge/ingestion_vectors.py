"""Stage first-pass embeddings before publishing any points to the shared index."""

from __future__ import annotations

import asyncio
import struct
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from itertools import batched
from typing import BinaryIO

from packages.knowledge.contracts import SparseEncoding
from packages.knowledge.models import DocumentChunk
from packages.knowledge.vector_cache import _pack, _unpack

Vectors = tuple[Sequence[Sequence[float]], Sequence[SparseEncoding]]


class StagingUnavailable(Exception):
    """Local scratch I/O failed. The revision may be retried."""


async def _io(operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except (OSError, struct.error) as exc:
        raise StagingUnavailable from exc


def _write(file: BinaryIO, dimension: int, vectors: Vectors) -> None:
    # Reuse the exact cache format and its finite/shape/order validation. Never
    # serialize document text, locators or provider objects to the scratch file.
    for dense, sparse in zip(*vectors, strict=True):
        encoded = _pack(sparse, None)
        file.write(_pack(dense, dimension))
        file.write(struct.pack("!I", len(encoded)))
        file.write(encoded)


def _read(file: BinaryIO, dimension: int, count: int) -> Vectors:
    dense = []
    sparse = []
    for _ in range(count):
        dense.append(_unpack(file.read(dimension * 8), dimension))
        (size,) = struct.unpack("!I", file.read(4))
        payload = file.read(size)
        if len(payload) != size:
            raise OSError("Incomplete temporary vector batch")
        sparse.append(_unpack(payload, None))
    return dense, sparse


async def encoded_batches(
    chunks: Sequence[DocumentChunk],
    *,
    batch_size: int,
    dimension: int,
    encode: Callable[[tuple[DocumentChunk, ...]], Awaitable[Vectors]],
    first_pass: bool,
) -> AsyncIterator[tuple[tuple[DocumentChunk, ...], Vectors]]:
    if not first_pass or len(chunks) <= batch_size:
        # INDEXING is already a replay of potentially visible points.
        for batch in batched(chunks, batch_size):
            yield batch, await encode(batch)
        return

    # Only one batch is resident at a time. The caller closes this generator
    # on cancellation, loss of ownership, provider failure and early returns.
    file = await _io(tempfile.TemporaryFile)
    try:
        for batch in batched(chunks, batch_size):
            await _io(_write, file, dimension, await encode(batch))
        await _io(file.seek, 0)
        for batch in batched(chunks, batch_size):
            yield batch, await _io(_read, file, dimension, len(batch))
    finally:
        await _io(file.close)
