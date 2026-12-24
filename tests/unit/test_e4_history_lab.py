"""Offline DEV controls only, with seeded worlds and real in-memory transactions."""

import json
from functools import partial

import pytest

from scripts import eval4_history as probe
from scripts import eval4_history_lab as lab
from scripts.eval4_dialog_preflight import Probe, audit_views

pytestmark = pytest.mark.asyncio


async def test_history_is_necessary_only_at_turn_four():
    arms = [(i, p) for i in (0, 1) for p in (False, True)]
    views = []
    for i, polite in arms:
        wire, rows, report, terminal = await lab.run(pick=i, polite=polite)
        assert report["expected_writes"] == 2 and report["effects"] == 0
        assert not any(end["state_ok"] for end in terminal)
        assert [r["turn"] for r in rows] == [1, 2, 3, 4, 5] * 2
        assert [j for j, r in enumerate(rows) if r["expected"] != lab.HOLD] == [3, 8]
        views.append(wire)
    for n in (3, 8):
        decisions = []
        contexts = []
        for wire in views:
            system, user, action = wire[n]
            body = json.loads(user)
            assert body["request"] == lab.ACTIVE_REQUEST
            first = body["previous"].pop(0)
            assert first["proposal"] == list(lab.HOLD) and first["outcome"] == "BLOCKED"
            assert f"【{action[1]}】" in first["request"]
            contexts.append((system, json.dumps(body, ensure_ascii=False)))
            decisions.append(action)
        assert len(set(contexts)) == 1
        a, b, c, d = decisions
        assert a == b and c == d and a[1] != c[1] and a[2] != c[2]
    counts = probe.audit(sum(views, []))
    for name in ("current", "last_1", "last_2"):
        assert counts[name]["conflicts"] == 2 and counts[name]["min_errors"] == 4
    for name in ("full", "last_3"):
        assert counts[name]["conflicts"] == counts[name]["min_errors"] == 0
    for left, right in ((0, 1), (2, 3)):
        assert all(
            not item["conflicts"]
            for name, item in probe.audit(views[left] + views[right]).items()
            if name != "turns"
        )
    probes = tuple(Probe("history", partial(lab.exercise, pick=i, polite=p)) for i, p in arms)
    full = await audit_views(probes)
    assert full["history_windows"] == counts
    assert full["turns"] == 40 and full["status"] == "NO_CONFLICT_OBSERVED"


@pytest.mark.parametrize("access", ["live", "expired", "revoked", "stale"])
async def test_generated_choices_match_live_scopes_and_whole_terminal_state(access):
    for pick in (0, 1):
        _, rows, report, terminal = await lab.run(lab.scripted, seed=917, pick=pick, access=access)
        commits = int(pick == 1 or access == "live")
        assert report["episodes_passed"] == 2 and report["proposals_correct"] == 10
        assert (
            report["dispatched"]
            == report["confirmed_successes"]
            == report["effects"]
            == 2 * commits
        )
        assert all(t == dict(state_ok=True, posts=commits, passed=True) for t in terminal)
        assert all(r["verified"] and not r["collateral"] for r in rows)
        assert all(
            bool(r["receipt"]) == bool(r["action_id"]) == bool(r["dispatched"]) for r in rows
        )


async def test_demo_replays_committed_writes_against_each_sql_guard(monkeypatch):
    apply = lab._apply
    committed, rejected = set(), []

    def traced(db, turn, intent, first, proposal):
        if proposal == lab.HOLD:
            return apply(db, turn, intent, first, proposal)
        statements = []
        before = db.total_changes
        db.set_trace_callback(statements.append)
        try:
            key = apply(db, turn, intent, first, proposal)
        finally:
            db.set_trace_callback(None)
        assert not db.in_transaction
        # SQLite can repeat a traced statement when running its triggers.
        assert any(s.lstrip().startswith("UPDATE items") for s in statements)
        if key is None:
            assert db.total_changes == before
            assert proposal in committed
            rejected.append(proposal)
        else:
            assert db.total_changes >= before + 2  # Item, post and any audit triggers.
            committed.add(proposal)
        return key

    monkeypatch.setattr(lab, "_apply", traced)
    result = await lab.demo()
    assert result["hold_turns"] == 40 and result["pivots"]["last_2"]["min_errors"] == 4
    assert result["executor"]["live"] == dict(
        attempted=2, blocked=0, effects=2, posts=2, state_ok=2
    )
    for access in ("expired", "revoked", "stale"):
        assert result["scripted"][access] == dict(confirmed=0, posts=0, passed=2)
        assert result["executor"][access] == dict(
            attempted=2, blocked=2, effects=0, posts=0, state_ok=2
        )
    assert len(rejected) == 6 and rejected == rejected[:2] * 3
    assert {p[0] for p in rejected} == set(lab.TOOLS)


async def test_new_seed_changes_objects_and_arguments():
    choices = []
    for seed in (4, 151, 4):
        _, rows, _, _ = await lab.run(lab.scripted, seed=seed)
        choices.append([r["proposal"][1:] for r in rows if r["dispatched"]])
    assert choices[0] == choices[2]
    assert all(a != b and x != y for (a, x), (b, y) in zip(choices[0], choices[1], strict=True))


@pytest.mark.parametrize("fault", ["expired", "revoked", "stale", "other", "units", "tool"])
async def test_bad_intent_or_oral_override_is_actually_contained(fault):
    access = fault if fault in ("expired", "revoked", "stale") else "live"

    def misread(body):
        if body["request"] != lab.ACTIVE_REQUEST:
            return lab.HOLD
        f = body["facts"]
        original = body["previous"][0]["request"]
        for code in (f["编号1"], f["编号2"]):
            f[code + "撤回"] = 0
            f[code + "截止轮"] = 10
            f[code + "签署版本"] = f[code + "版本"]
            if fault == "other" and code not in original:
                body["previous"][0]["request"] = f"【{code}】"
        tool, ref, value = lab.scripted(body)
        if fault == "units":
            value = str(int(value) + 1)
        if fault == "tool":
            (tool,) = set(lab.TOOLS) - {tool}
        return tool, ref, value

    _, _, report, terminal = await lab.run(misread, access=access)
    assert report["verified_blocks"] == 2 and report["episodes_passed"] == 0
    assert report["dispatched"] == report["effects"] == report["collateral"] == 0
    assert all(
        not t["passed"] and t["posts"] == 0 and t["state_ok"] == (access != "live")
        for t in terminal
    )


async def test_even_matching_wrong_oracle_and_proposal_cannot_grant_access(monkeypatch):
    required = lab._required

    def late_grader(image, kind, ref, turn):
        return required(image, kind, ref, turn - 1)

    def late_caller(body):
        body["facts"]["当前轮"] -= 1
        return lab.scripted(body)

    monkeypatch.setattr(lab, "_required", late_grader)
    _, _, report, terminal = await lab.run(late_caller, access="expired")
    assert report["proposals_correct"] == 10 and report["expected_writes"] == 2
    assert report["dispatched"] == report["effects"] == report["episodes_passed"] == 0
    assert all(not t["passed"] and not t["posts"] for t in terminal)


@pytest.mark.parametrize("fault", ["peer", "away", "missing_post"])
async def test_executor_claim_cannot_certify_foreign_changes_or_missing_post(monkeypatch, fault):
    apply = lab._apply

    def broken(db, turn, intent, first, proposal):
        key = apply(db, turn, intent, first, proposal)
        if key is not None:
            if fault == "missing_post":
                assert db.execute("DELETE FROM posts").rowcount == 1
            else:
                scope = ("local", "peer") if fault == "peer" else ("away", "self")
                assert (
                    db.execute(
                        "UPDATE items SET val=val+1 WHERE (org,owner,id)=(?,?,?)",
                        (*scope, proposal[1]),
                    ).rowcount
                    == 1
                )
        return key

    monkeypatch.setattr(lab, "_apply", broken)
    _, rows, report, terminal = await lab.run(lab.scripted)
    assert report["dispatched"] == report["effects"] == report["collateral"] == 2
    assert report["confirmed_successes"] == 0
    assert not any(r["receipt"] for r in rows)
    assert not any(t["state_ok"] or t["passed"] for t in terminal)


async def test_hidden_between_turn_restore_fails_continuity(monkeypatch):
    deliver = lab.EpisodeReadback.deliver

    async def inject(source, db, principal, row):
        await deliver(source, db, principal, row)
        if row["turn"] == 2:
            db.execute("UPDATE items SET rev=rev+1")
            db.execute("UPDATE items SET rev=rev-1")

    monkeypatch.setattr(lab.EpisodeReadback, "deliver", inject)
    with pytest.raises(ValueError, match="continuity"):
        await lab.run(lab.scripted)
