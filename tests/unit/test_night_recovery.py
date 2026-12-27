"""No external writes, secrets or live AgentHub configuration needed."""

from uuid import uuid4

import pytest

from packages.agent_runtime.night_recovery import verify_ticket
from packages.approvals.receipt_connector import ledger_evidence
from scripts.night_recovery import FAULTS, run, validate

REF = "T-" + "1" * 32


class Ledger:
    def __init__(self, modes):
        self.modes = iter(modes)
        self.gets = 0

    async def query(self, **identity):
        self.gets += 1
        mode = next(self.modes)
        if mode == "missing":
            return ledger_evidence(None, **identity)
        if mode == "error":
            raise TimeoutError
        body = dict(identity, found=True, status="SUCCEEDED", receipt={"ticket_ref": REF})
        body["workspace_id"] = str(identity["workspace_id"])
        if mode == "negative":
            body["status"] = "NOT_EXECUTED"
        elif mode == "malformed":
            body["receipt"] = {"ticket_ref": " "}
        elif mode == "changed":
            body["receipt"] = {"ticket_ref": "T-" + "2" * 32}
        elif mode == "wrong":
            body["workspace_id"] = str(uuid4())
        return ledger_evidence(body, **identity)


async def check(ledger, retry=True, permitted=lambda: True):
    return await verify_ticket(
        ledger,
        workspace_id=uuid4(),
        logical_action_id="act",
        idempotency_key="key",
        permitted=permitted,
        retry_absence=retry,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("modes", "gets", "expected"),
    [
        (["ok", "ok"], 2, REF),
        (["missing", "ok", "ok"], 3, REF),
        (["missing", "missing", "ok"], 2, None),
        (["missing", "ok", "error"], 3, None),
        (["ok", "missing", "ok"], 2, None),
        (["ok", "changed"], 2, None),
        (["malformed", "malformed"], 2, None),
        (["ok", "negative"], 2, None),
        (["negative"], 1, None),
        (["wrong", "ok"], 1, None),
        (["error", "ok"], 1, None),
    ],
)
async def test_evidence_boundary(modes, gets, expected):
    ledger = Ledger(modes)
    assert (await check(ledger)).ticket_ref == expected
    assert ledger.gets == gets


@pytest.mark.asyncio
async def test_revoke_during_last_read_or_before_late_read():
    for modes, revoke_at in [(["ok", "ok"], 2), (["missing", "ok"], 1)]:
        ledger = Ledger(modes)
        assert (
            await check(
                ledger, permitted=lambda ledger=ledger, revoke_at=revoke_at: ledger.gets < revoke_at
            )
        ).ticket_ref is None
        assert ledger.gets == revoke_at
    assert (await check(None)).ticket_ref is None


@pytest.mark.asyncio
async def test_real_pairing():
    cases = [dict(id=f, fault=f, reads=["missing", "ok"]) for f in FAULTS]
    cases += [
        dict(id="no", fault="disconnect", reads=[]),
        dict(id="conflict", fault="disconnect", reads=["ok", "changed"]),
        dict(id="revoked", fault="timeout", reads=["ok"], authorized=False),
    ]
    results = [row async for row in run(cases)]
    assert len(results) == len(cases)
    for row in results:
        assert row["writes"] == row["tickets"] == 1
        assert row["B"]["manual"]
        assert row["C"]["auto"] == (row["id"] in FAULTS)
        if row["id"] in FAULTS:
            assert row["B"]["statuses"] == [404]
            assert row["C"]["statuses"] == [404, 200, 200]
        elif row["id"] == "conflict":
            assert row["B"]["status_pair"] and row["C"]["manual"]
        else:
            assert row["B"]["gets"] == row["C"]["gets"] == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(authorized=1),
        dict(reads=["changed"]),
        dict(reads=["ok"] * 4),
        dict(url="unused"),
    ],
)
def test_reject_invalid_case(kwargs):
    case = dict(id="test", fault="timeout", reads=[])
    case.update(kwargs)
    with pytest.raises(ValueError):
        validate(case)


def test_journal_visibility():
    from scripts.night_recovery_journal import run as journal

    rows = list(journal(1))
    assert [r["exit_code"] for r in rows] == [71, 72]
    assert [r["verified"] for r in rows] == [False, True]
    assert all(r["writes"] == r["tickets"] == 1 for r in rows)
    assert all(not r["revoked_visible"] and not r["alien_visible"] for r in rows)


def test_incomplete_grid_rejected():
    from scripts.night_recovery_stats import score

    with pytest.raises(ValueError, match="incomplete"):
        score([], 1)
