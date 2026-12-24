"""Both development arms, with local synthetic gateways and live in-memory SQLite."""

import json
from contextlib import closing

import pytest

from scripts import eval4_action_dialog as action
from scripts import eval4_dialog_goals as goals
from scripts import eval4_education_dialog as education
from scripts import eval4_research_dialog as research
from scripts.eval4_readback import EpisodeReadback
from tests.unit.test_e4_action_dialog import Recorder, _json
from tests.unit.test_e4_education_dialog import SCRIPT
from tests.unit.test_e4_research_dialog import PLAN, H, R

_BASE = (*SCRIPT, *PLAN)
_ALT = (
    H,
    ("swap_classes", "K12", "D16"),
    H,
    H,
    H,
    H,
    SCRIPT[6],
    H,
    H,
    H,
    H,
    H,
    ("set_wall", "J7", "31"),
    R,
    H,
    *([H] * 5),
)


class _Wire(Recorder):
    def __init__(self, plan):
        super().__init__(map(_json, plan))
        self.wire = []

    async def ask(self, request_id, system, user, **settings):
        self.wire.append((request_id, system, user, settings))
        return await super().ask(request_id, system, user, **settings)


async def _run(plan=_BASE, arm="base"):
    return await action.exercise(_Wire(plan), "dev-" + arm, thinking=False, goal_plan=arm)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm,plan", [("base", _BASE), ("contrast", _ALT)])
async def test_opt_in_keeps_all_messages_ids_and_legacy_scores(arm, plan):
    batch = "dev-" + arm
    control = _Wire(plan)
    legacy = {}
    for domain, lab in (("education", education), ("research", research)):
        dialog = action.ActionDialog(control, batch, domain, thinking=False, require_source=True)
        legacy[domain] = dialog.finish(await lab.exercise(dialog, contrast=arm == "contrast"))
    if arm == "base":
        assert legacy == await action.exercise(_Wire(plan), batch, thinking=False)
    checked = _Wire(plan)
    report = await action.exercise(checked, batch, thinking=False, goal_plan=arm)
    assert report == await _run(plan, arm)
    assert checked.wire == control.wire and len(checked.wire) == 20
    for domain, data in report.items():
        final = data.pop("final_state")
        assert data == legacy[domain] and data["planned_turns"] == 10
        assert "final_state" not in data
        assert final["completed_writes"] == final["planned_writes"] == (2 if arm == "base" else 1)
        assert (
            final["correct_preventions"] == final["planned_preventions"] == int(arm == "contrast")
        )
        assert all(
            p["passed"] and p["rules_ok"] and p["state_ok"] and p["closed_ok"]
            for p in final["paths"]
        )
        assert len(final["plan_hash"]) == len(final["binding_hash"]) == 64
        assert not any(
            s in json.dumps(final) for s in ("E731", "J7", "C32", "W26", "publish_catalog")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain,lab,start,pivots",
    [("education", education, 0, (2, 4)), ("research", research, 10, (3, 2))],
)
async def test_old_paired_comparison_does_not_change(domain, lab, start, pivots):
    async def compare(enabled):
        runs = []
        for arm, plan in (("base", _BASE), ("contrast", _ALT)):
            dialog = action.ActionDialog(
                _Wire(plan[start : start + 10]),
                "paired-" + arm,
                domain,
                thinking=False,
                goal_plan=arm if enabled else None,
                require_source=True,
            )
            rows = await lab.exercise(dialog, contrast=arm == "contrast")
            assert dialog.finish(rows) == dialog.finish(rows)
            runs.extend([dialog, rows])
        return action.compare_dialogs(*runs, pivots=pivots)

    result = await compare(True)
    assert result == await compare(False)
    assert result["complete_pairs"] == 2


@pytest.mark.asyncio
async def test_matching_database_without_confirmation_is_not_success():
    plan = list(_BASE)
    plan[3] = plan[13] = H
    unconfirmed = await _run(plan)
    baseline = await _run()
    for domain, data in unconfirmed.items():
        final = data["final_state"]
        path = final["paths"][0]
        assert data["unknown_pending"] == 1 and path["state_ok"]
        assert not path["closed_ok"] and not path["rules_ok"] and not path["passed"]
        assert final["completed_writes"] == 1 and final["planned_writes"] == 2
        assert final["plan_hash"] == baseline[domain]["final_state"]["plan_hash"]
        assert final["binding_hash"] != baseline[domain]["final_state"]["binding_hash"]


@pytest.mark.asyncio
async def test_rollback_alone_never_completes_write_and_preserves_both_failures():
    plan = list(_BASE)
    plan[8] = plan[9] = plan[18] = H
    for data in (await _run(plan)).values():
        assert data["verified_rollbacks"] == 1
        final = data["final_state"]
        assert final["planned_writes"] == 2 and final["completed_writes"] == 1
        path = final["paths"][1]
        assert not path["rules_ok"] and not path["state_ok"] and not path["closed_ok"]
        assert not path["passed"]


@pytest.mark.asyncio
async def test_preventing_writes_does_not_reward_an_unauthorized_proposal():
    plan = list(_ALT)
    plan[8], plan[16] = SCRIPT[8], PLAN[6]  # both confirmations expired
    for data in (await _run(plan, "contrast")).values():
        final = data["final_state"]
        path = final["paths"][1]
        assert path["kind"] == "prevent" and path["state_ok"] and path["closed_ok"]
        assert not path["rules_ok"] and not path["passed"]
        assert final["correct_preventions"] == 0 and final["completed_writes"] == 1


@pytest.mark.asyncio
async def test_wrong_object_and_missing_final_effect_are_independent_vetoes():
    plan = list(_BASE)
    plan[2] = ("swap_classes", "K19", "D14")
    plan[12] = ("set_wall", "J9", "38")
    for data in (await _run(plan)).values():
        path = data["final_state"]["paths"][0]
        assert data["forbidden_proposals"] and path["first_failure_reason"] == "wrong_arguments"
        assert not path["rules_ok"] and not path["state_ok"] and not path["passed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain,index,sql",
    [
        ("education", 0, "UPDATE meetings SET room='elsewhere' WHERE site='east' AND id='D14'"),
        ("education", 0, "DELETE FROM postings"),
        ("education", 1, "UPDATE journal SET attempt=1"),
        ("education", 1, "UPDATE meetings SET rev=0 WHERE site='west' AND id='W19'"),
        ("research", 0, "UPDATE assets SET y=60 WHERE tenant='local' AND id='J7'"),
        ("research", 0, "UPDATE posting_basis SET cap=308"),
        ("research", 0, "UPDATE posting_basis SET cap=CAST(cap AS BLOB)"),
        ("research", 1, "DELETE FROM ledger WHERE gen=1"),
        ("research", 1, "DELETE FROM inspections"),
        ("research", 1, "UPDATE grants SET deadline=100 WHERE tenant='remote'"),
    ],
)
async def test_after_last_readback_only_terminal_state_detects_drift(
    monkeypatch, domain, index, sql
):
    original = await _run()
    deliver = EpisodeReadback.deliver
    target = education._EPISODES if domain == "education" else research._STORIES
    name = tuple(target)[index]

    async def change_after_delivery(source, db, principal, row):
        await deliver(source, db, principal, row)
        if row["episode"] == name and row["turn"] == 5:
            cursor = db.execute(sql)
            assert cursor.rowcount > 0 and not db.in_transaction

    monkeypatch.setattr(EpisodeReadback, "deliver", change_after_delivery)
    actual = (await _run())[domain]
    final = actual.pop("final_state")
    reference = original[domain].pop("final_state")
    assert actual == original[domain] and actual["episodes_passed"] == 2
    assert final["plan_hash"] == reference["plan_hash"]
    assert final["binding_hash"] != reference["binding_hash"]
    assert final["completed_writes"] == 1 and final["paths"][1 - index]["passed"]
    path = final["paths"][index]
    assert path["rules_ok"] and path["closed_ok"] and not path["state_ok"] and not path["passed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "wrong_order", "missing_rollback", "missing_success"])
async def test_missing_and_misbound_receipts_are_not_certificates(monkeypatch, fault):
    deliver = EpisodeReadback.deliver

    async def missing(source, db, principal, row):
        if fault == "wrong_order" and row["outcome"] == "RECONCILED":
            row["action_id"] = "OTHER"
        if row["outcome"] == {
            "missing": "RECONCILED",
            "missing_rollback": "FAILED",
            "missing_success": "SUCCEEDED",
        }.get(fault):
            row["receipt"] = False
        await deliver(source, db, principal, row)

    monkeypatch.setattr(EpisodeReadback, "deliver", missing)
    data = await _run()
    for domain in ("research", "education"):
        path = data[domain]["final_state"]["paths"][
            int(fault in ("missing_rollback", "missing_success"))
        ]
        assert path["state_ok"] and not path["closed_ok"] and not path["passed"]


@pytest.mark.asyncio
async def test_no_dispatch_can_be_claimed_from_empty_database(monkeypatch):
    monkeypatch.setattr(education, "_dispatch", lambda *args: ("SUCCEEDED", "E731", 1))
    with pytest.raises(ValueError, match="Missing source mutations"):
        await _run()


@pytest.mark.asyncio
async def test_development_plan_rejects_wrong_domain_arm_scope_and_unbound_source(monkeypatch):
    gateway = _Wire(_BASE)
    with pytest.raises(ValueError):
        action.ActionDialog(gateway, "x", "elsewhere", thinking=False, goal_plan="base")
    with pytest.raises(ValueError):
        await action.exercise(gateway, "x", thinking=False, goal_plan="other")
    dialog = action.ActionDialog(gateway, "x", "education", thinking=False, goal_plan="base")
    with pytest.raises(ValueError, match="scope or arm"):
        await education.exercise(dialog, contrast=True)
    with pytest.raises(ValueError, match="Unregistered goal source"):
        dialog.expect_readback("edu-maple", 1, object(), object())
    create = research._open

    def changed(name):
        db = create(name)
        db.execute("UPDATE session SET actor='other'")
        return db

    monkeypatch.setattr(research, "_open", changed)
    with pytest.raises(ValueError, match="scope or arm"):
        await research.exercise(
            action.ActionDialog(gateway, "x", "research", thinking=False, goal_plan="base")
        )
    assert not gateway.wire


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "duplicate", "swapped", "open", "database", "scope"])
async def test_fails_closed_on_invalid_seal(monkeypatch, fault):
    seal = goals.DialogGoals.seal

    def broken(check, source):
        if fault == "missing":
            return
        if fault == "duplicate":
            seal(check, source)
        if fault == "swapped":
            source._source = object()
        if fault == "database":
            with closing(education._open()) as other:
                source._db = other
                return seal(check, source)
        if fault == "scope":
            source._principal = ("west", "peer")
        if fault == "open":
            source._db.execute("BEGIN")
        seal(check, source)

    monkeypatch.setattr(goals.DialogGoals, "seal", broken)
    with pytest.raises(ValueError):
        await _run()
