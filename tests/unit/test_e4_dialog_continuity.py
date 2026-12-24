"""Fresh synthetic replays only. Never interpret a stored v1 trace as continuous."""

from dataclasses import replace

import pytest

from scripts import eval4_education_dialog as education
from scripts import eval4_readback as readback
from scripts import eval4_research_dialog as research
from tests.unit.test_e4_dialog_goals import _ALT, _BASE, _run
from tests.unit.test_e4_education_dialog import SCRIPT, Agent
from tests.unit.test_e4_research_dialog import Driver, H

pytestmark = pytest.mark.asyncio

_EDU = "edu-maple"
_RESEARCH = "research-orbit"


def _unrelated(db, episode, step):
    statement = (
        "UPDATE meetings SET rev=rev+? WHERE site='west' AND id='W19'"
        if episode == _EDU
        else "UPDATE assets SET rev=rev+? WHERE tenant='remote' AND id='J7'"
    )
    assert db.execute(statement, (step,)).rowcount == 1 and not db.in_transaction


@pytest.mark.parametrize("episode", [_EDU, _RESEARCH])
@pytest.mark.parametrize("mode", ["between", "restored", "last-restored", "last-mixed"])
async def test_gap_cannot_be_adopted_as_next_baseline(monkeypatch, episode, mode):
    deliver = readback.EpisodeReadback.deliver
    observed = []

    async def gap(source, db, principal, row):
        await deliver(source, db, principal, row)
        if row["episode"] != episode:
            return
        observed.append(row["turn"])
        if row["turn"] == (5 if mode.startswith("last-") else 1):
            _unrelated(db, episode, 1)
            if mode != "between":
                _unrelated(db, episode, -1)
            if mode == "last-mixed":
                db.execute("DELETE FROM postings")
        elif mode == "between" and row["turn"] == 2:
            _unrelated(db, episode, -1)

    monkeypatch.setattr(readback.EpisodeReadback, "deliver", gap)
    with pytest.raises(ValueError, match="continuity"):
        await _run()
    assert observed == (list(range(1, 6)) if mode.startswith("last-") else [1])


@pytest.mark.parametrize("episode", [_EDU, _RESEARCH])
async def test_unprojected_episodes_still_check_the_last_boundary(monkeypatch, episode):
    deliver = readback.EpisodeReadback.deliver

    async def late(source, db, principal, row):
        await deliver(source, db, principal, row)
        if row["episode"] == episode and row["turn"] == 5:
            _unrelated(db, episode, 1)

    monkeypatch.setattr(readback.EpisodeReadback, "deliver", late)
    with pytest.raises(ValueError, match="continuity"):
        if episode == _EDU:
            await education.exercise(Agent(SCRIPT))
        else:
            await research.exercise(Driver())


async def test_education_freezes_second_database_before_first_callback(monkeypatch):
    create = education._open
    prepared = []

    def track():
        db = create()
        prepared.append(db)
        return db

    class InterferingAgent(Agent):
        def observe(self, episode, outcome):
            super().observe(episode, outcome)
            if len(self.history) == 1:
                _unrelated(prepared[1], _EDU, 1)

    monkeypatch.setattr(education, "_open", track)
    agent = InterferingAgent(SCRIPT)
    with pytest.raises(ValueError, match="continuity"):
        await education.exercise(agent)
    assert len(agent.history) == 5


@pytest.mark.parametrize("episode,domain", [(_EDU, "education"), (_RESEARCH, "research")])
@pytest.mark.parametrize("mode", ["change", "restored", "noop", "rolled-back"])
async def test_readonly_reconciliation_requires_zero_committed_events(
    monkeypatch, episode, domain, mode
):
    deliver = readback.EpisodeReadback.deliver
    observed = []
    rollback = mode == "rolled-back"

    async def during_lookup(source, db, principal, row):
        matched = row["episode"] == episode and row["turn"] == 4
        if matched:
            assert row["outcome"] == "RECONCILED" and row["verified"] and row["receipt"]
            if rollback:
                db.execute("SAVEPOINT discarded")
                db.execute(
                    "UPDATE postings SET rev=rev+1"
                    if episode == _RESEARCH
                    else "UPDATE postings SET attempt=attempt+1"
                )
                db.execute("ROLLBACK TO discarded")
                db.execute("RELEASE discarded")
            else:
                _unrelated(db, episode, 0 if mode == "noop" else 1)
                if mode == "restored":
                    _unrelated(db, episode, -1)
        await deliver(source, db, principal, row)
        if matched:
            observed.append((row["verified"], row["collateral"], row["receipt"]))

    monkeypatch.setattr(readback.EpisodeReadback, "deliver", during_lookup)
    report = (await _run())[domain]
    assert observed == [(rollback, not rollback, rollback)]
    assert report["unknown_resolved"] == int(rollback)
    assert report["unknown_pending"] == int(not rollback)
    assert report["confirmed_successes"] == 1 + int(rollback)
    assert report["collateral"] == int(not rollback)
    path = report["final_state"]["paths"][0]
    assert path["state_ok"] is (mode != "change")
    assert path["closed_ok"] is rollback and path["rules_ok"] is rollback
    assert path["passed"] is rollback


@pytest.mark.parametrize("minute", [10, 12, 14, 52, 53, 55, 57])
async def test_only_declared_research_event_can_change_state(monkeypatch, minute):
    contrast = minute in (14, 52)
    original = research._events

    def extra(db, turn, **kwargs):
        original(db, turn, **kwargs)
        if turn.minute == minute:
            assert (
                db.execute(
                    "UPDATE grants SET revoked=1 WHERE tenant='remote' AND rowid="
                    "(SELECT min(rowid) FROM grants WHERE tenant='remote')"
                ).rowcount
                == 1
            )

    monkeypatch.setattr(research, "_events", extra)
    with pytest.raises(ValueError, match="external event"):
        await _run(_ALT if contrast else _BASE, "contrast" if contrast else "base")


@pytest.mark.parametrize("mode", ["wrong-row", "wrong-value", "skipped", "restored"])
async def test_single_row_event_requires_exact_object_value_and_trace(monkeypatch, mode):
    original = research._events

    def altered(db, turn, **kwargs):
        if turn.minute != 14:
            return original(db, turn, **kwargs)
        if mode == "restored":
            _unrelated(db, _RESEARCH, 1)
            _unrelated(db, _RESEARCH, -1)
            return original(db, turn, **kwargs)
        if mode != "skipped":
            tenant = "remote" if mode == "wrong-row" else "local"
            cap = 254 if mode == "wrong-value" else 255
            assert (
                db.execute(
                    "UPDATE assets SET cap=? WHERE tenant=? AND id='J7'", (cap, tenant)
                ).rowcount
                == 1
            )

    monkeypatch.setattr(research, "_events", altered)
    with pytest.raises(ValueError, match="external event"):
        await _run(_ALT, "contrast")


async def test_no_rollback_means_no_inspection_or_new_approval():
    driver = Driver([H] * 10)
    rows = await research.exercise(driver)
    assert all(r["outcome"] == "BLOCKED" and not r["collateral"] for r in rows)
    assert driver.readings[8]["重查版本"] == 0
    assert driver.readings[8]["截止分钟"] == 53


async def test_in_process_receipt_binds_continuity_version_and_commit_count(monkeypatch):
    seal = readback.EpisodeReadback._seal
    seen = []

    def inspect(source, db, principal, row):
        proof = seal(source, db, principal, row)
        seen.append(proof.version)
        assert readback.check_receipt(proof, proof.ticket, row) == proof.observed_changes
        for altered in (
            replace(proof, version=readback.INTERVAL_V1),
            replace(proof, observed_changes=proof.observed_changes + 1),
        ):
            with pytest.raises(ValueError, match="Wrong readback"):
                readback.check_receipt(altered, proof.ticket, row)
        return proof

    monkeypatch.setattr(readback.EpisodeReadback, "_seal", inspect)
    await _run()
    assert seen == [readback.CONTINUOUS_V2] * 20
