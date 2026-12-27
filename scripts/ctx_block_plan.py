"""Freeze balanced, inseparable trajectory families before fetching case content."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction

from scripts.ctx_blocks import BlockLedger, _digest, _hash, _permit, _require
from scripts.eval4_gateway import _request_hash


@dataclass(frozen=True)
class Family:
    # Opaque canonical content digest, shared across releases, never a topic or answer.
    digest: str
    domain: str
    # (side, arm, repetition, decision, original physical request id)
    slots: tuple[tuple[int, int, int, int, str], ...]


@dataclass(frozen=True)
class FrozenBlocks:
    binding: str
    blocks: tuple[tuple[Family, ...], ...]
    width: int

    def ledger(self, directory):
        return BlockLedger(
            directory,
            manifest=self.binding,
            requests=tuple(s[-1] for block in self.blocks for f in block for s in f.slots),
            block_size=self.width,
            registered=True,
        )

    def recover_stopped_usage(self, directory, *, registry, authorize, publication):
        """Reconcile previously journaled usage without opening a holdout or a model.

        Caller supplies the original protected registry and the live authorization
        check for the published experiment. A stopped writer cannot be re-enabled.
        """
        _permit(authorize)
        release = _digest(publication)
        with self.ledger(directory).reconcile_stopped() as ledger:
            opened = ledger.status()["exposures"]
            _require(0 < opened <= len(self.blocks))
            registration = ledger.registration()
            registry_uri = registry.resolve(strict=True).as_uri() + "?mode=ro"
            db = sqlite3.connect(registry_uri, uri=True)
            try:
                db.execute("BEGIN")
                for index, block in enumerate(self.blocks[:opened]):
                    for family in block:
                        record = db.execute(
                            "SELECT publication,plan,block FROM exposures WHERE digest=?",
                            (family.digest,),
                        ).fetchall()
                        _require(record == [(release, registration, index)])
                return ledger.recover_metering(registration=registration, authorize=authorize)
            finally:
                db.close()

    def open_native_block(self, ledger, index, *, registry, authorize, publication):
        """Content-free registry shared by all holdouts of this authority.

        The caller pins the protected registry path. It must also enforce the native
        published-version exposure gate. Commit the irreversible family reservation
        first. If interrupted, only the identical plan and block can finish opening.
        """
        _require(type(index) is int and 0 <= index < len(self.blocks))
        _require(ledger.binding == self.ledger(ledger.directory).binding)
        pending = ledger.next_ids()
        _require(pending and set(pending) <= {s[-1] for f in self.blocks[index] for s in f.slots})
        pinned = ledger.registration()
        release = _digest(publication)
        _permit(authorize)
        # Never silently recreate a missing registry after a restore.
        db = sqlite3.connect(registry.resolve(strict=True).as_uri() + "?mode=rw", uri=True)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                _permit(authorize)
                for family in self.blocks[index]:
                    entry = (release, pinned, index)
                    row = db.execute(
                        "SELECT publication,plan,block FROM exposures WHERE digest=?",
                        (family.digest,),
                    ).fetchone()
                    if row is None:
                        db.execute(
                            "INSERT INTO exposures VALUES (?,?,?,?)", (family.digest, *entry)
                        )
                    else:
                        _require(row == entry)
        finally:
            db.close()
        _permit(authorize)
        ledger._open(index)


def init_registry(path):
    # Operator bootstrap only. Never called by a recovery path.
    with path.open("xb"):
        pass
    db = sqlite3.connect(path)
    try:
        db.execute(
            "CREATE TABLE exposures(digest TEXT PRIMARY KEY,publication TEXT NOT NULL,"
            "plan TEXT NOT NULL, block INTEGER NOT NULL)"
        )
    finally:
        db.close()


def freeze(families, *, manifest, block_families, repetitions=3, decisions=2):
    """Freeze already materialized *metadata* but never decode held-out prompts."""
    _digest(manifest)
    _require(type(block_families) is int and 1 <= block_families <= 2500)
    _require(type(repetitions) is int and 1 <= repetitions <= 32)
    _require(type(decisions) is int and 1 <= decisions <= 32)
    expected = {
        (s, a, r, d)
        for s in range(2)
        for a in range(2)
        for r in range(repetitions)
        for d in range(decisions)
    }
    families = tuple(families)
    _require(0 < len(families) * len(expected) <= 2500)
    _require(len({_digest(f.digest) for f in families}) == len(families))
    grouped = defaultdict(list)
    keys = set()
    for family in families:
        _require(type(family.domain) is str and 0 < len(family.domain) <= 80)
        _require(type(family.slots) is tuple and len(family.slots) == len(expected))
        for slot in family.slots:
            _require(
                type(slot) is tuple and len(slot) == 5 and all(type(n) is int for n in slot[:-1])
            )
            key = _request_hash(slot[-1])
            _require(key not in keys)
            keys.add(key)
        _require({s[:-1] for s in family.slots} == expected)
        grouped[family.domain].append(family)
    # Midpoint quantiles interleave unequal inventories without splitting twins.
    order = sorted(
        (Fraction(2 * i + 1, len(group)), domain, f.digest, f)
        for domain, group in grouped.items()
        for i, f in enumerate(group)
    )
    blocks = tuple(
        tuple(x[-1] for x in order[j : j + block_families])
        for j in range(0, len(order), block_families)
    )
    binding = _hash([manifest, block_families, [(f.domain, f.digest, f.slots) for *_, f in order]])
    return FrozenBlocks(binding, blocks, min(block_families, len(families)) * len(expected))
