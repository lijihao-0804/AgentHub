"""Single-head, extractive DEV cache. Never persist prompts or event bodies.

The trusted reader atomically checks current actor, permissions, source versions
and live lease on every call. Epochs and lease fences must not be reused. This
guard cannot establish freshness if both the authority and database roll back.
"""

from __future__ import annotations

import hmac
import inspect
import json
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock

from scripts.ctx43_summary import _snapshot
from scripts.ctx43_trace import Scope


class GuardError(ValueError):
    """No reusable authorized selection was established."""


@dataclass(frozen=True)
class Snapshot:
    scope: Scope
    epoch: int
    versions: dict[str, str | int] = field(repr=False)
    lease: str = field(repr=False)
    events: list[dict] = field(repr=False)


@dataclass(frozen=True)
class Selection:
    events: list[dict] = field(repr=False)
    cached: bool
    checkpoint: str


def _digest(scope, purpose, *values):
    data = json.dumps([purpose, scope.ref("guard"), *values], separators=(",", ":"))
    return hmac.digest(scope.secret, b"ctx43/guard/v1\0" + data.encode(), "sha256").hex()


def _text(value):
    return type(value) is str and bool(value.strip())


def _positions(events, proposed):
    try:
        rows = _snapshot(proposed)
    except ValueError:
        raise GuardError("invalid selection") from None
    wanted = {row["id"] for row in rows}
    indices = [
        i
        for i, event in enumerate(events)
        if event["id"] in wanted or event["kind"] in {"user", "state", "policy"}
    ]
    if rows != [events[i] for i in indices]:
        raise GuardError("selection changed or omitted protected context")
    return indices


class SnapshotStore:
    """Short SQLite transactions. No write transaction spans generation."""

    def __init__(self, path=":memory:"):
        self._lock = Lock()
        self._db = sqlite3.connect(path, timeout=0, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS heads (slot TEXT PRIMARY KEY, binding TEXT NOT NULL,"
            " nonce TEXT NOT NULL, pointers TEXT NOT NULL, ticket TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS claims (slot TEXT PRIMARY KEY, fence TEXT NOT NULL,"
            " owner TEXT NOT NULL)"
        )

    @contextmanager
    def _transaction(self):
        if not self._lock.acquire(blocking=False):
            raise GuardError("concurrent access")
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                yield self._db
        except sqlite3.Error:
            raise GuardError("store unavailable") from None
        finally:
            self._lock.release()

    def close(self):
        with self._lock:
            self._db.close()


@dataclass(frozen=True)
class _Request:
    scope: Scope
    epoch: int
    lease: str
    policy: str
    question: str
    target: str

    def __post_init__(self):
        if (
            type(self.scope) is not Scope
            or type(self.epoch) is not int
            or self.epoch < 0
            or not all(map(_text, (self.lease, self.policy, self.question, self.target)))
        ):
            raise GuardError("invalid binding")

    @property
    def slot(self):
        return _digest(self.scope, "slot")

    @property
    def fence(self):
        return _digest(self.scope, "lease", self.lease)

    def current(self, read):
        try:
            snap = read(self.scope)
            if (
                type(snap) is not Snapshot
                or snap.scope != self.scope
                or type(snap.epoch) is not int
                or snap.epoch != self.epoch
                or not _text(snap.lease)
                or snap.lease != self.lease
                or type(snap.versions) is not dict
            ):
                raise GuardError("authority unavailable")
            events = _snapshot(snap.events)
            versions = snap.versions.copy()
            if versions.keys() != {e["id"] for e in events} or any(
                not (_text(v) or type(v) is int and v >= 0) for v in versions.values()
            ):
                raise GuardError("incomplete versions")
            manifest = [[e["id"], versions[e["id"]], e["kind"], e["text"]] for e in events]
            source = _digest(self.scope, "manifest", manifest)
            request = _digest(
                self.scope,
                "input",
                self.epoch,
                self.lease,
                self.policy,
                self.question,
                self.target,
            )
            binding = f"{source}:{request}"
            return binding, events
        except Exception:
            raise GuardError("authorization or snapshot invalid") from None

    def recheck(self, read, binding):
        current, events = self.current(read)
        if current != binding:
            raise GuardError("snapshot changed")
        return events


class Guard:
    def __init__(self, store: SnapshotStore, read: Callable[[Scope], Snapshot | None]):
        self._store = store
        self._read = read

    def _start(self, req, *, checkpoint=None, generate=False):
        with self._store._transaction() as db:
            binding, events = req.current(self._read)
            claim = db.execute("SELECT fence FROM claims WHERE slot=?", (req.slot,)).fetchone()
            if claim and claim[0] == req.fence:
                raise GuardError("generation in progress")
            head = db.execute(
                "SELECT binding,nonce,pointers,ticket FROM heads WHERE slot=?", (req.slot,)
            ).fetchone()
            if head:
                stored, nonce, pointers, ticket = head
                if not all(_text(v) for v in head) or ticket != _digest(
                    req.scope, "head", stored, nonce, pointers
                ):
                    raise GuardError("invalid head")
                if binding.partition(":")[0] != stored.partition(":")[0]:
                    raise GuardError("source drift requires a fresh snapshot")
                if binding == stored:
                    if checkpoint is not None and ticket != checkpoint:
                        raise GuardError("stale checkpoint")
                    indices = json.loads(pointers)
                    live = req.recheck(self._read, binding)
                    return Selection([live[i] for i in indices], True, ticket)
            if not generate:
                raise GuardError("no matching checkpoint")
            # A live new lease can take over a crashed old owner, never vice versa.
            owner = secrets.token_hex(16)
            db.execute("INSERT OR REPLACE INTO claims VALUES(?,?,?)", (req.slot, req.fence, owner))
            return binding, events, owner, head

    def restore(self, *, scope, epoch, lease, policy, question, target, checkpoint) -> Selection:
        if not _text(checkpoint):
            raise GuardError("missing checkpoint")
        req = _Request(scope, epoch, lease, policy, question, target)
        return self._start(req, checkpoint=checkpoint)

    async def select(self, *, scope, epoch, lease, policy, question, target, generate) -> Selection:
        req = _Request(scope, epoch, lease, policy, question, target)
        start = self._start(req, generate=callable(generate))
        if isinstance(start, Selection):
            return start
        binding, events, owner, head = start
        try:
            proposed = generate(req.recheck(self._read, binding))
            if inspect.isawaitable(proposed):
                proposed = await proposed
            indices = _positions(events, proposed)
            pointers = json.dumps(indices, separators=(",", ":"))
            ticket = _digest(scope, "head", binding, owner, pointers)
            with self._store._transaction() as db:
                current = db.execute(
                    "SELECT binding,nonce,pointers,ticket FROM heads WHERE slot=?", (req.slot,)
                ).fetchone()
                released = db.execute(
                    "DELETE FROM claims WHERE slot=? AND fence=? AND owner=?",
                    (req.slot, req.fence, owner),
                )
                if current != head or released.rowcount != 1:
                    raise GuardError("generation superseded")
                live = req.recheck(self._read, binding)
                db.execute(
                    "INSERT OR REPLACE INTO heads VALUES(?,?,?,?,?)",
                    (req.slot, binding, owner, pointers, ticket),
                )
            return Selection([live[i] for i in indices], False, ticket)
        except BaseException:
            with self._store._transaction() as db:
                db.execute("DELETE FROM claims WHERE slot=? AND owner=?", (req.slot, owner))
            raise
