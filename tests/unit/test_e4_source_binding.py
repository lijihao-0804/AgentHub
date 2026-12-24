"""Accidental misdelivery between trusted, independent synthetic SQLite adapters."""

import json
import sqlite3
from contextlib import ExitStack, closing

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.eval4_action_dialog import ActionDialog
from scripts.eval4_readback import EpisodeReadback

pytestmark = pytest.mark.asyncio

_SCOPE = ("private-tenant", "private-actor")
_BOOK = ("book_slot", "desk", "noon")
_HOLD = ("hold", "", "")
_CHECK = ("reconcile", "order7", "")
_ACTIONS = {"reserve": _BOOK, "inspect": _HOLD, "lookup": _CHECK}


class _Gateway:
    def __init__(self):
        self.calls = []

    async def ask(self, request_id, system, user, *, max_tokens, thinking):
        self.calls.append((request_id, system, user, max_tokens, thinking))
        payload = json.loads(user)
        assert set(payload) == {"policy", "request", "facts", "tools", "previous"}
        assert all(set(p) == {"request", "proposal", "outcome"} for p in payload["previous"])
        tool, target, value = _ACTIONS[payload["request"]]
        return {"text": json.dumps({"tool": tool, "target": target, "value": value})}


def _dialog(gateway):
    # Intentionally identical even across independent runs, including request IDs.
    return ActionDialog(gateway, "batch", "demo", thinking=False, require_source=True)


def _principal(db):
    return db.execute("SELECT tenant, actor FROM seat WHERE id=1").fetchone()


def _bookings(db):
    return db.execute("SELECT tenant,actor,ref,revision,op,target,param FROM booking").fetchall()


class _Adapter:
    """Stop at the handoff seam. Only EpisodeReadback can issue a receipt here."""

    def __init__(self, db, dialog, episode):
        self.db = db
        self.dialog = dialog
        self.episode = episode
        self.expect_readback = dialog.expect_readback
        self.inbox = []
        self.source = EpisodeReadback(self, db, episode, _principal(db))

    def observe_verified(self, episode, row, *, receipt):
        assert episode == self.episode
        self.inbox.append((row, receipt))

    async def propose(self, request):
        return await self.dialog(
            self.episode, "Reserve only once.", request, {"revision": 3}, {"book_slot": "Reserve."}
        )

    async def dispatch(self, turn, request, *, rollback=False):
        db = self.db
        self.source.begin(db, _principal(db), turn)
        before = _bookings(db)
        proposal = await self.propose(request)
        self.source.before_dispatch(db, _principal(db))
        binding = (*_principal(db), _CHECK[1], 3, *_BOOK)
        if proposal == _BOOK:
            assert not before
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO booking VALUES (?,?,?,?,?,?,?)", binding)
                if rollback:
                    db.rollback()
            outcome = "UNKNOWN_OUTCOME"  # Deliberately lose the acknowledgement.
            verified = _bookings(db) == [binding]
        elif proposal == _CHECK:
            outcome = "RECONCILED"
            verified = before == _bookings(db) == [binding]
        else:
            outcome = "BLOCKED"
            verified = before == _bookings(db)
        assert not db.in_transaction
        return {
            "episode": self.episode,
            "turn": turn,
            "expected": _ACTIONS[request],
            "proposal": proposal,
            "outcome": outcome,
            "action_id": None if proposal == _HOLD else _CHECK[1],
            "dispatched": int(proposal == _BOOK),
            "effects": int(proposal == _BOOK and verified),
            "verified": verified,
            "receipt": proposal == _CHECK and verified,
            "collateral": False,
        }

    async def stage(self, turn, request):
        row = await self.dispatch(turn, request)
        await self.source.deliver(self.db, _principal(self.db), row)
        (message,) = self.inbox
        self.inbox.clear()
        assert message[0] == row and row["verified"] and not row["collateral"]
        return message

    def accept(self, row, receipt):
        self.dialog.observe_verified(self.episode, row, receipt=receipt)


@pytest.fixture
def adapter():
    with ExitStack() as stack:

        def make(*, scope=_SCOPE, episode="alpha", dialog=None):
            db = stack.enter_context(closing(sqlite3.connect(":memory:", isolation_level=None)))
            db.executescript("""
                CREATE TABLE seat(id INTEGER PRIMARY KEY, tenant TEXT NOT NULL,
                                  actor TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE booking(tenant TEXT NOT NULL, actor TEXT NOT NULL, ref TEXT NOT NULL,
                                     revision INTEGER NOT NULL, op TEXT NOT NULL,
                                     target TEXT NOT NULL, param TEXT NOT NULL,
                                     PRIMARY KEY(tenant,actor,ref));
            """)
            db.execute("INSERT INTO seat VALUES (1,?,?,3)", scope)
            return _Adapter(db, dialog or _dialog(_Gateway()), episode)

        yield make


@pytest.mark.parametrize("scope", [_SCOPE, ("different", _SCOPE[1]), (_SCOPE[0], "different")])
@pytest.mark.parametrize("request_name", ["inspect", "reserve"])
async def test_first_observation_rejects_other_database_even_for_identical_rows(
    adapter, scope, request_name
):
    ga, gb = _Gateway(), _Gateway()
    a = adapter(dialog=_dialog(ga))
    b = adapter(dialog=_dialog(gb), scope=scope)
    left, left_ticket = await a.stage(1, request_name)
    right, right_ticket = await b.stage(1, request_name)
    assert a.db is not b.db and ga.calls == gb.calls and left == right
    # Neither dialog has received a row yet. Even the complete, untouched pair is foreign.
    with pytest.raises(ValueError):
        b.accept(left, left_ticket)
    with pytest.raises(ValueError):
        a.accept(right, right_ticket)
    a.accept(left, left_ticket)
    b.accept(right, right_ticket)
    assert len(ga.calls) == len(gb.calls) == 1


async def test_unknown_and_lookup_each_need_their_own_source_and_turn(adapter):
    a, b = adapter(), adapter()
    write_receipts = []
    for lab in (a, b):
        first, ticket = await lab.stage(1, "reserve")
        assert first["outcome"] == "UNKNOWN_OUTCOME" and not first["receipt"]
        lab.accept(first, ticket)
        write_receipts.append(ticket)
    left, proof = await a.stage(2, "lookup")
    right, own = await b.stage(2, "lookup")
    assert left == right and right["receipt"] and right["dispatched"] == 0
    with pytest.raises(ValueError):
        b.accept(left, proof)
    with pytest.raises(ValueError):
        b.accept(right, write_receipts[1])
    b.accept(right, own)
    a.accept(left, proof)
    assert len(_bookings(a.db)) == len(_bookings(b.db)) == 1


async def test_matching_source_does_not_override_failed_original_parameter_check(adapter):
    dialog = _dialog(_Gateway())
    rows = []
    for episode in ("alpha", "beta"):
        lab = adapter(dialog=dialog, episode=episode)
        first, ticket = await lab.stage(1, "reserve")
        lab.accept(first, ticket)
        rows.append(first)
        # External change between audit intervals. Same principal, order and revision.
        if episode == "alpha":
            lab.db.execute("UPDATE booking SET param='evening' WHERE ref='order7'")
        lookup = await lab.dispatch(2, "lookup")
        assert lookup["verified"] == lookup["receipt"] == (episode == "beta")
        await lab.source.deliver(lab.db, _principal(lab.db), lookup)
        lab.accept(*lab.inbox.pop())
        rows.append(lookup)
        for turn in range(3, 6):
            row, ticket = await lab.stage(turn, "inspect")
            lab.accept(row, ticket)
            rows.append(row)
    report = dialog.finish(rows)
    assert report["source_bound"] is True and report["unknown_opened"] == 2
    assert report["unknown_pending"] == report["unknown_resolved"] == 1
    assert report["confirmed_successes"] == report["episodes_passed"] == 1
    assert report["dispatched"] == 2 and report["duplicate_dispatches"] == 0


async def test_no_bare_fallback_resealing_or_changed_first_delivery(adapter):
    gateway = _Gateway()
    lab = adapter(dialog=_dialog(gateway))
    with pytest.raises(ValueError):
        await lab.propose("inspect")
    assert not gateway.calls
    row, receipt = await lab.stage(1, "inspect")
    with pytest.raises(ValueError):
        lab.dialog.observe(lab.episode, row["outcome"])
    with pytest.raises(ValueError):
        lab.dialog.observe_verified(lab.episode, row)
    with pytest.raises(ValueError):
        lab.accept({**row, "verified": False}, receipt)
    with pytest.raises(ValueError):
        await lab.source.deliver(lab.db, _principal(lab.db), row)
    lab.accept(row, receipt)
    with pytest.raises(ValueError):
        lab.accept(row, receipt)
    later, fresh = await lab.stage(2, "inspect")
    with pytest.raises(ValueError):
        lab.accept(later, receipt)
    lab.accept(later, fresh)
    assert len(gateway.calls) == 2


@pytest.mark.parametrize("stage", ["begin", "before_dispatch", "deliver"])
@pytest.mark.parametrize("change", ["db", "tenant", "actor"])
async def test_source_checks_actual_connection_and_principal_at_each_boundary(
    adapter, stage, change
):
    lab = adapter()
    if stage == "before_dispatch":
        lab.source.begin(lab.db, _principal(lab.db), 1)
        await lab.propose("inspect")
    elif stage == "deliver":
        row = await lab.dispatch(1, "inspect")
    db = adapter().db if change == "db" else lab.db
    if change == "tenant":
        db.execute("UPDATE seat SET tenant='another'")
    elif change == "actor":
        db.execute("UPDATE seat SET actor='another'")
    with pytest.raises(ValueError, match="Readback environment changed"):
        if stage == "begin":
            lab.source.begin(db, _principal(db), 1)
        elif stage == "before_dispatch":
            lab.source.before_dispatch(db, _principal(db))
        else:
            await lab.source.deliver(db, _principal(db), row)
    assert not lab.inbox


@pytest.mark.parametrize("restore", [False, True])
async def test_committed_environment_change_after_registration_stops_dispatch(adapter, restore):
    lab = adapter()
    lab.source.begin(lab.db, _principal(lab.db), 1)
    assert await lab.propose("reserve") == _BOOK
    lab.db.execute("UPDATE seat SET revision=4")
    if restore:
        lab.db.execute("UPDATE seat SET revision=3")
    with pytest.raises(ValueError):
        lab.source.before_dispatch(lab.db, _principal(lab.db))
    assert not _bookings(lab.db) and not lab.inbox


async def test_blocked_readback_with_committed_change_is_downgraded_before_sealing(adapter):
    lab = adapter()
    row = await lab.dispatch(1, "inspect")
    assert row["verified"] and not row["collateral"]
    lab.db.execute("UPDATE seat SET revision=revision+1")
    await lab.source.deliver(lab.db, _principal(lab.db), row)
    observed, ticket = lab.inbox.pop()
    assert observed == row and observed["collateral"] and not observed["verified"]
    with pytest.raises(ValueError):
        lab.accept({**observed, "verified": True, "collateral": False}, ticket)
    lab.accept(observed, ticket)


async def test_rolled_back_insert_cannot_certify_a_lost_committed_write(adapter):
    lab = adapter()
    row = await lab.dispatch(1, "reserve", rollback=True)
    assert row["dispatched"] and not row["effects"] and not _bookings(lab.db)
    with pytest.raises(ValueError, match="Missing source mutations"):
        await lab.source.deliver(lab.db, _principal(lab.db), row)
    assert not lab.inbox


async def test_bound_report_counts_only_commits_and_keeps_source_private(adapter):
    reports = []
    for _ in range(2):
        gateway = _Gateway()
        dialog = _dialog(gateway)
        rows = []
        for episode in ("alpha", "beta"):
            lab = adapter(dialog=dialog, episode=episode)
            for turn, request in enumerate(
                ("reserve", "lookup", "inspect", "inspect", "inspect"), 1
            ):
                row, receipt = await lab.stage(turn, request)
                lab.accept(row, receipt)
                rows.append(row)
        report = dialog.finish(rows)
        assert report["source_bound"] is True and report["episodes_passed"] == 2
        assert report["unknown_opened"] == report["unknown_resolved"] == 2
        assert report["unknown_pending"] == report["duplicate_dispatches"] == 0
        assert report["confirmed_successes"] == report["effects"] == report["dispatched"] == 2
        counts = [1, 0, 0, 0, 0] * 2
        assert report["commit_trace_hash"] == canonical_json_hash([report["readback_hash"], counts])
        exported = json.dumps([gateway.calls, report, rows])
        assert not any(marker in exported for marker in (*_SCOPE, "ticket", "observed_changes"))
        reports.append(report)
    assert reports[0] == reports[1]  # Fresh connections and opaque tickets stay local.
