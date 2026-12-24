"""In-process source binding for synthetic SQLite tools.

The independent verifier in each trusted adapter owns the subject, operation,
generation and effects checks. The ephemeral ticket prevents accidental cross-
environment delivery. It does not authenticate an adversarial adapter.
"""

from dataclasses import dataclass
from inspect import isawaitable

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.eval4_sqlite_audit import SQLiteAudit

# In-process evidence only. A previously exported aggregate has no continuity proof.
INTERVAL_V1 = "sqlite-interval-v1"
CONTINUOUS_V2 = "sqlite-continuous-v2"


@dataclass(eq=False, slots=True)
class _Witness:
    """Shared by one source's live receipts. Never exported or reconstructed."""

    source: object
    version: str
    terminal_turn: int | None = None


@dataclass(frozen=True, slots=True)
class _Receipt:
    ticket: object
    row_hash: str
    observed_changes: int
    version: str
    witness: _Witness


class EpisodeReadback:
    """An environment instance is local to one ordered episode and one principal."""

    def __init__(self, decide, db, episode, principal, *, repeat_updates=None, continuous=False):
        self._decide = decide
        self._db = db
        self._episode = episode
        self._principal = _scope(principal)
        # Standalone interval users can still have arbitrary external inputs.
        # Both multi-turn adapters explicitly opt in before the first callback.
        self._audit = SQLiteAudit(db, repeat_updates=repeat_updates or {}, continuous=continuous)
        self._source = object()
        self._witness = _Witness(self._source, self.version)
        self._ticket = None
        self._sent = False
        self._turn = 0

    @property
    def version(self):
        return CONTINUOUS_V2 if self._audit.continuous else INTERVAL_V1

    def _check(self, db, principal):
        if self._witness.terminal_turn is not None:
            raise ValueError("Readback source already sealed")
        if db is not self._db or self._principal != _scope(principal):
            raise ValueError("Readback environment changed")

    def external_event(self, db, principal, change):
        self._check(db, principal)
        if self._ticket is not None:
            raise ValueError("External event during active observation")
        return self._audit.external_event(change)

    def finish_episode(self, goals):
        witness = self._witness
        if (
            witness.terminal_turn is not None
            or witness.source is not self._source
            or witness.version != self.version
            or goals is not getattr(self._decide, "_dialog_goals", None)
            or self._ticket is not None
        ):
            raise ValueError("Invalid or duplicate readback seal")
        if self.version == INTERVAL_V1:
            if goals is not None:
                raise ValueError("Continuous goal source required")
            witness.terminal_turn = self._turn
            return
        self._audit.check_terminal(projected=goals is not None)
        if goals is not None:
            goals.seal(self)
        witness.terminal_turn = self._turn
        seal = getattr(self._decide, "seal_readback", None)
        if callable(seal):
            seal(self._episode, self._source, self.version, self._turn)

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
        # attempt, including explicit rollback. A lookup must have zero writes.
        if (row["dispatched"] or row["effects"]) and not writes:
            raise ValueError("Missing source mutations")
        readonly = _readonly(row)
        if not ok or (writes and readonly):
            row.update(verified=False, collateral=True)
            if readonly:
                row["receipt"] = False
        digest = canonical_json_hash([self.version, writes, row])
        receipt = _Receipt(self._ticket, digest, writes, self.version, self._witness)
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


def _readonly(row):
    return (
        not row["dispatched"]
        or row["outcome"] in ("BLOCKED", "RECONCILED")
        or row["proposal"][0] == "reconcile"
    )


def check_receipt(receipt, ticket, row):
    if (
        type(receipt) is not _Receipt
        or ticket is None
        or receipt.ticket is not ticket
        or getattr(receipt, "version", None) not in (INTERVAL_V1, CONTINUOUS_V2)
        or type(getattr(receipt, "witness", None)) is not _Witness
        or receipt.witness.version != receipt.version
        or type(receipt.observed_changes) is not int
        or receipt.observed_changes < 0
        or receipt.row_hash != canonical_json_hash([receipt.version, receipt.observed_changes, row])
    ):
        raise ValueError("Wrong readback source or content")
    return receipt.observed_changes
