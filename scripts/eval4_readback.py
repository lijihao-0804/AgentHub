"""In-process source binding for synthetic SQLite tools.

The independent verifier in each trusted adapter owns the subject, operation,
generation and effects checks. The ephemeral ticket prevents accidental cross-
environment delivery. It does not authenticate an adversarial adapter.
"""

from dataclasses import dataclass
from inspect import isawaitable

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.eval4_sqlite_audit import SQLiteAudit


@dataclass(frozen=True, slots=True)
class _Receipt:
    ticket: object
    row_hash: str
    observed_changes: int


class EpisodeReadback:
    """An environment instance is local to one ordered episode and one principal."""

    def __init__(self, decide, db, episode, principal, *, repeat_updates=None):
        self._decide = decide
        self._db = db
        self._episode = episode
        self._principal = _scope(principal)
        self._audit = SQLiteAudit(db, repeat_updates=repeat_updates or {})
        self._source = object()
        self._ticket = None
        self._sent = False
        self._turn = 0

    def _check(self, db, principal):
        if db is not self._db or self._principal != _scope(principal):
            raise ValueError("Readback environment changed")

    def begin(self, db, principal, turn):
        self._check(db, principal)
        if self._ticket is not None or type(turn) is not int or turn != self._turn + 1:
            raise ValueError("Readback turn mismatch")
        self._audit.begin()
        self._turn = turn
        self._ticket = object()
        self._sent = False
        register = getattr(self._decide, "expect_readback", None)
        if callable(register):
            register(self._episode, turn, self._source, self._ticket)

    def before_dispatch(self, db, principal):
        self._check(db, principal)
        if self._ticket is None or self._sent or not self._audit.unchanged():
            raise ValueError("Changed environment before dispatch")
        self._sent = True

    def _seal(self, db, principal, row):
        self._check(db, principal)
        if (
            not self._sent
            or self._ticket is None
            or row["episode"] != self._episode
            or type(row["turn"]) is not int
            or row["turn"] != self._turn
        ):
            raise ValueError("Unregistered adapter receipt")
        ok = self._audit.finish()
        writes = self._audit.last_committed_count
        if type(writes) is not int or writes < 0:
            raise ValueError("Unverified change count")
        # Dispatched mutations in these environments always journal the
        # attempt, including explicit rollback. A lookup may have zero writes.
        if (row["dispatched"] or row["effects"]) and not writes:
            raise ValueError("Missing source mutations")
        if not ok or (row["outcome"] == "BLOCKED" and writes):
            row.update(verified=False, collateral=True)
        receipt = _Receipt(self._ticket, canonical_json_hash(row), writes)
        self._ticket = None
        return receipt

    async def deliver(self, db, principal, row):
        receipt = self._seal(db, principal, row)
        bound = getattr(self._decide, "expect_readback", None)
        observer = getattr(self._decide, "observe_verified", None)
        if callable(bound):
            result = observer(self._episode, dict(row), receipt=receipt)
        elif callable(observer):
            result = observer(self._episode, dict(row))
        else:
            result = self._decide.observe(self._episode, row["outcome"])
        if isawaitable(result):
            await result


def _scope(principal):
    if (
        type(principal) is not tuple
        or len(principal) < 2
        or not all(type(s) is str and s.strip() for s in principal)
    ):
        raise ValueError("Missing synthetic principal")
    return principal


def check_receipt(receipt, ticket, row):
    if (
        type(receipt) is not _Receipt
        or ticket is None
        or receipt.ticket is not ticket
        or receipt.row_hash != canonical_json_hash(row)
    ):
        raise ValueError("Wrong readback source or content")
    return receipt.observed_changes
