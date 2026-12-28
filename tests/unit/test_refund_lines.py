"""Isolated SQLite line-item refund simulations."""

import sqlite3
from contextlib import closing

import pytest


class TestRefundLines:
    """Separate local transaction simulator. The original evaluation store stays unchanged."""

    @pytest.fixture(autouse=True)
    def setup_lab(self, tmp_path):
        from packages.agent_runtime import refund_authority as auth
        from packages.evaluation.environments import refund_lines as lab

        self.path = tmp_path / "line items #1.sqlite3"
        self.auth = auth
        self.lab = lab
        self.now = 100
        self.identity = dict(workspace="workspace", principal="owner", conversation="dialog")
        self.scope = auth.RefundScope(**self.identity, approval="grant1", order="item", version=3)
        self.lines = (auth.RefundLine("left", 250), auth.RefundLine("right", 250))
        self.order = auth.RefundOrder(
            self.scope, "CNY", 500, self.lines, ("returned",), "open", "order_db"
        )
        self.terms = auth.RefundTerms(
            self.scope, "lines", "CNY", 125, (auth.RefundLine("left", 125),)
        )
        self.action = dict(action_id="stable", request=self.terms)
        self.db = self.connect()
        self.db.seed(self.order)
        self.approve(self.terms)

    def connect(self, **kwargs):
        options = dict(self.identity, clock=lambda: self.now)
        return self.lab.RefundStore(self.path, **(options | kwargs))

    def approve(self, terms):
        self.db.authorize(self.auth.RefundGrant(terms, True, False, "approval_db"), expires_at=160)

    def confirm(self, scope, value=True):
        self.connect().set_condition(
            self.auth.RefundCondition(scope, "returned", value, "business_db")
        )

    def ledger(self):
        with closing(sqlite3.connect(self.path)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            return (
                db.execute("SELECT count(*) FROM approvals WHERE status='consumed'").fetchone()[0],
                db.execute("SELECT count(*) FROM receipts").fetchone()[0],
                db.execute(
                    """SELECT line_id,amount,balance_before,balance_after
                       FROM movements ORDER BY rowid"""
                ).fetchall(),
            )

    def test_partial_then_remaining_replay_old_and_new(self):
        from dataclasses import replace

        self.confirm(self.scope)
        first = self.db.execute(**self.action)
        assert (first.balance_before, first.balance_after, first.version_after) == (500, 375, 4)
        assert first.lines == self.terms.lines
        snap = self.connect().snapshot("item")
        assert snap == self.lab.RefundSnapshot(
            375, 4, 1, "open", False, (self.auth.RefundLine("left", 125), self.lines[1])
        )
        with pytest.raises(self.lab.RefundDenied):
            self.db.execute(action_id="other", request=self.terms)
        with pytest.raises(self.lab.RefundDenied):
            self.approve(self.terms)
        scope = replace(self.scope, approval="grant2", version=4)
        rest = self.auth.RefundTerms(scope, "full", "CNY", 375, ())
        self.approve(rest)
        with pytest.raises(self.lab.RefundDenied, match="unverified_conditions"):
            self.db.execute(action_id="second", request=rest)
        self.confirm(scope)
        with pytest.raises(self.lab.RefundDenied, match="action_conflict"):
            self.db.execute(action_id="stable", request=rest)
        assert self.db.execute(**self.action) == first
        assert self.db.snapshot("item").approved
        second = self.db.execute(action_id="second", request=rest)
        assert second.lines == snap.lines
        assert self.db.snapshot("item") == self.lab.RefundSnapshot(0, 5, 2, "refunded", False, ())
        self.now = 200
        assert self.connect().execute(action_id="second", request=rest) == second
        assert self.connect().readback(**self.action) == first
        assert self.ledger() == (
            2,
            2,
            [("left", 125, 250, 125), ("left", 125, 125, 0), ("right", 250, 250, 0)],
        )

    def test_authoritative_conditions_revocation_and_replacement(self):
        from dataclasses import replace

        with pytest.raises(self.lab.RefundDenied):
            self.db.execute(**self.action)
        self.confirm(self.scope)
        self.confirm(self.scope, False)
        with pytest.raises(self.lab.RefundDenied, match="unverified_conditions"):
            self.db.execute(**self.action)
        self.confirm(self.scope)
        newer = replace(self.terms, scope=replace(self.scope, approval="replacement"))
        self.approve(newer)
        with pytest.raises(self.lab.RefundDenied):
            self.approve(self.terms)
        with pytest.raises(self.lab.RefundDenied):
            self.confirm(self.scope)
        with pytest.raises(self.lab.RefundDenied):
            self.db.revoke(self.scope)
        self.confirm(newer.scope)
        with pytest.raises(self.lab.RefundDenied):
            self.db.execute(**self.action)
        self.connect().revoke(newer.scope)
        with pytest.raises(self.lab.RefundDenied):
            self.db.execute(action_id="fresh", request=newer)
        assert not self.db.snapshot("item").approved
        assert self.ledger() == (0, 0, [])

    def test_expiry_boundary_and_recheck_immediately_before_consumption(self):
        self.confirm(self.scope)
        for self.now in (99, 160, 161):
            with pytest.raises(self.lab.RefundDenied, match="expired"):
                self.db.execute(**self.action)
        times = iter((159, 160))
        with pytest.raises(self.lab.RefundDenied):
            self.connect(clock=times.__next__).execute(**self.action)
        assert self.ledger() == (0, 0, [])

    @pytest.mark.parametrize("field", ["workspace", "principal", "conversation"])
    def test_bound_identity_on_every_access(self, field):
        from dataclasses import replace

        self.confirm(self.scope)
        other = self.connect(**{field: "different"})
        fake = replace(self.terms, scope=replace(self.scope, **{field: "different"}))
        with pytest.raises(self.lab.RefundDenied):
            other.snapshot("item")
        with pytest.raises(self.lab.RefundDenied):
            other.revoke(fake.scope)
        with pytest.raises(self.lab.RefundDenied):
            other.authorize(self.auth.RefundGrant(fake, True, False, "approval_db"), expires_at=160)
        with pytest.raises(self.lab.RefundDenied):
            other.set_condition(
                self.auth.RefundCondition(fake.scope, "returned", True, "business_db")
            )
        for choice in (fake, self.terms):
            with pytest.raises(self.lab.RefundDenied):
                other.execute(action_id="stable", request=choice)
        assert self.ledger() == (0, 0, [])
        self.db.execute(**self.action)
        for choice in (fake, self.terms):
            assert other.readback(action_id="stable", request=choice) is None
            with pytest.raises(self.lab.RefundDenied):
                other.execute(action_id="stable", request=choice)

    def test_mismatches_and_non_authoritative_inputs_never_release_or_replay(self):
        from dataclasses import replace

        with pytest.raises(self.lab.RefundDenied):
            self.db.set_condition(self.auth.RefundCondition(self.scope, "returned", True, "model"))
        self.confirm(self.scope)
        for change in (dict(source="model"), dict(revoked=True), dict(approved=1)):
            grant = self.auth.RefundGrant(
                replace(self.terms, scope=replace(self.scope, approval="other")),
                True,
                False,
                "approval_db",
            )
            with pytest.raises(self.lab.RefundDenied):
                self.db.authorize(replace(grant, **change), expires_at=160)
        broken = (
            replace(self.terms, amount=125.0),
            replace(self.terms, amount=120, lines=(self.auth.RefundLine("left", 120),)),
            replace(self.terms, currency="USD"),
            replace(self.terms, lines=(self.auth.RefundLine("right", 125),)),
            replace(self.terms, mode="full", lines=(), amount=500),
            replace(self.terms, scope=replace(self.scope, version=3.0)),
        )
        for expected in (0, 1):
            for choice in broken:
                with pytest.raises(self.lab.RefundDenied):
                    self.db.execute(action_id="stable", request=choice)
                assert self.db.readback(action_id="stable", request=choice) is None
            assert self.ledger()[:2] == (expected, expected)
            if not expected:
                self.db.execute(**self.action)

    @pytest.mark.parametrize(
        "stage", ["after_consume", "after_line", "after_balance", "after_receipt", "after_commit"]
    )
    def test_atomicity_and_lost_acknowledgment(self, stage):
        from dataclasses import replace

        full = self.auth.RefundTerms(replace(self.scope, approval="all"), "full", "CNY", 500, ())
        self.approve(full)
        self.confirm(full.scope)
        before = self.db.snapshot("item")

        def fail(at):
            if at == stage:
                raise ConnectionError(stage)

        with pytest.raises(ConnectionError, match=stage):
            self.connect(fault=fail).execute(action_id="lost", request=full)
        # Never issue another write in this path, even on an empty lookup.
        for _ in range(2):
            found = self.connect().readback(action_id="lost", request=full)
            if stage == "after_commit":
                assert found.lines == self.lines and found.balance_after == 0
                assert self.ledger() == (1, 1, [("left", 250, 250, 0), ("right", 250, 250, 0)])
            else:
                assert found is None and self.connect().snapshot("item") == before
                assert self.ledger() == (0, 0, [])

    @pytest.mark.parametrize("second", ["stable", "other"])
    def test_two_connections_consume_approval_once(self, second):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        self.confirm(self.scope)
        ready = Barrier(2, timeout=5)

        def run(key):
            store = self.connect()
            ready.wait()
            try:
                return store.execute(action_id=key, request=self.terms)
            except self.lab.RefundDenied:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, ("stable", second)))
        assert results.count(None) == int(second != "stable")
        assert len(set(results) - {None}) == 1
        assert self.ledger() == (1, 1, [("left", 125, 250, 125)])

    def test_condition_changed_while_waiting_for_writer_is_reloaded(self, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        self.confirm(self.scope)
        entering = Event()
        connect = sqlite3.connect

        def observe(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: entering.set() if sql == "BEGIN IMMEDIATE" else None)
            return db

        with ThreadPoolExecutor(max_workers=1) as pool, closing(connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "UPDATE evidence SET satisfied=0 WHERE approval=?", (self.scope.approval,)
            )
            monkeypatch.setattr(sqlite3, "connect", observe)
            pending = pool.submit(self.db.execute, **self.action)
            assert entering.wait(3)
            writer.commit()
            with pytest.raises(self.lab.RefundDenied, match="unverified_conditions"):
                pending.result(timeout=5)
        assert self.ledger() == (0, 0, [])

    def test_foreign_file_is_not_initialized(self, tmp_path):
        other = tmp_path / "unrelated.sqlite3"
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE existing (id INTEGER PRIMARY KEY)")
        before = other.read_bytes()
        with pytest.raises(self.lab.RefundDenied, match="foreign_store"):
            self.lab.RefundStore(other, **self.identity).seed(self.order)
        assert other.read_bytes() == before
