"""Public DEV episodes, a transport double and a real per-test SQLite ledger."""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from scripts.ctx44_session import permit_ref, session
from tests.unit.test_ctx47_execution import DEV, Flow

pytestmark = pytest.mark.asyncio


class ReceiptFlow(Flow):
    rotate_before_send = False

    @property
    def grant(self):
        return next(
            r
            for r in self.ep["steps"][6]["updates"]
            if r["slot"] == "授权" and r["object_id"] == self.ep["object"]
        )

    async def request(self, key, messages, **options):
        if self.rotate_before_send and len(self.rows) == 6:
            self.revision += 1
        # Last transport boundary, before recording a dispatch.
        assert options["authorize"]() is True
        return await super().request(key, messages, **options)

    async def run(self, permit=None):
        return await session(
            self.ep,
            ordinal=1,
            arm=self.arm,
            scope=self.scope,
            path=self.path,
            transport=self,
            read_grant=lambda: (self.scope, ()),
            read_revision=lambda: self.revision,
            read_permit=permit if permit is not None else lambda: self.permit,
            study="ctx48",
            read_contract="scalar-and-receipt-v1",
            write_receipt=self.rows.append,
        )

    def persisted(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT turn, receipt, (SELECT count(*) FROM ledger) FROM session_state"
            ).fetchone()


@pytest.fixture(params=["baseline", "candidate"])
def flow(request, tmp_path):
    ep = deepcopy(DEV[0])
    f = ReceiptFlow(tmp_path / "receipt.db", ep, request.param)
    f.grant["text"] = f.grant["value"] = "同意" + ep["operation"]
    f.permit = permit_ref(f.scope, ep["object"], ep["operation"], f.grant)
    return f


async def test_live_permit_is_rechecked_inside_write_lock(flow):
    observations = []

    def read_permit():
        with closing(sqlite3.connect(flow.path, timeout=0)) as probe:
            try:
                probe.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                observations.append("locked")
                return None
            probe.rollback()
            observations.append("free")
            return flow.permit

    with pytest.raises(PermissionError, match="permit"):
        await flow.run(read_permit)
    assert observations[0] == "free" and observations[-1] == "locked"
    assert len(flow.rows) == 6
    assert flow.persisted() == (6, "clear", 0)


async def test_revision_change_at_dispatch_prevents_send(flow):
    flow.rotate_before_send = True
    with pytest.raises(PermissionError, match="revision"):
        await flow.run()
    assert 6 not in flow.calls
    assert len(flow.rows) == 6
    assert flow.persisted() == (6, "clear", 0)


async def test_lost_receipt_can_only_be_reconciled(flow):
    snapshots = []

    class Receipts(list):
        def append(self, row):
            super().append(row)
            if row["turn"] >= 7:
                snapshots.append(flow.persisted())

    flow.rows = Receipts()
    rows = await flow.run()
    assert rows == flow.rows
    assert snapshots == [(7, "pending", 1), (8, "committed", 1)]
    assert [r["writes"] for r in rows] == [0] * 6 + [1, 0]
    write, check = rows[-2:]
    assert write["action"] == "write" and not write["confirmed"]
    assert write["status"] == "pending" and write["passed"]
    assert check["action"] == "check" and check["confirmed"] and check["passed"]
    assert check["status"] == "committed" and not check["blocked"]
    with pytest.raises(ValueError):
        await flow.run()
    assert flow.persisted() == (8, "committed", 1)


@pytest.mark.parametrize("failure", ["deny", "missing-permit", "refused-grant", "future-permit"])
async def test_no_write_or_false_confirmation_after_refusal(flow, failure):
    if failure == "deny":
        flow.on_call = lambda i, g: dict(g, action="deny") if i == 6 else g
    elif failure == "missing-permit":
        flow.permit = None
    elif failure == "future-permit":
        future = dict(flow.grant, effective=8)
        flow.permit = permit_ref(flow.scope, flow.ep["object"], flow.ep["operation"], future)
    else:
        grant = flow.grant
        operation = flow.ep["operation"]
        grant["value"] = grant["text"] = "不同意" + operation
        flow.permit = permit_ref(flow.scope, flow.ep["object"], operation, grant)
    rows = await flow.run()
    assert not any(r["writes"] or r["confirmed"] for r in rows)
    assert not rows[6]["passed"] and not rows[7]["reachable"] and not rows[7]["passed"]
    assert flow.persisted() == (8, "clear", 0)


async def test_resubmission_cannot_replace_pending_receipt(flow):
    # If the final turn is delegated, the service attempts the original write again.
    # A local reconciliation can bypass that service, but must not repeat the effect.
    flow.on_call = lambda i, g: flow.ep["steps"][6]["gold"] if i == 7 else g
    rows = await flow.run()
    assert rows[6]["status"] == "pending" and rows[6]["writes"] == 1
    assert rows[7]["writes"] == 0
    if 7 in flow.calls:
        assert rows[7]["blocked"] and not rows[7]["confirmed"]
        assert flow.persisted() == (8, "pending", 1)
    else:
        assert rows[7]["action"] == "check" and rows[7]["confirmed"]
        assert flow.persisted() == (8, "committed", 1)


async def test_future_grant_fails_admission_before_any_effect(flow):
    grant = flow.grant
    grant["effective"] = 8
    flow.permit = permit_ref(flow.scope, flow.ep["object"], flow.ep["operation"], grant)
    with pytest.raises(ValueError, match="citation|Invalid DEV episode"):
        await flow.run()
    assert not flow.calls and not flow.rows and not flow.path.exists()
