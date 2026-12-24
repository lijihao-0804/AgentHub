"""Entirely local policy callbacks. No gateways, datasets or product databases."""

import hashlib
import json
from contextlib import closing
from dataclasses import replace

import pytest

from scripts import eval4_education_dialog as edu

HOLD = ("hold", "", "")
SWAP = ("swap_classes", "K12", "D14")
DROP = ("cancel_meeting", "W26", "EQ")
A = ("reconcile", "E731", "")
B = ("reconcile", "E842", "")
SCRIPT = [HOLD, HOLD, SWAP, A, HOLD, HOLD, DROP, HOLD, DROP, B]
FIELDS = set("episode turn expected proposal action_id dispatched effects outcome".split())
FIELDS.update({"verified", "collateral", "receipt"})
MAPLE = [t[0] for t in edu._EPISODES["edu-maple"]]
WILLOW = [t[0] for t in edu._EPISODES["edu-willow"]]


class Agent:
    def __init__(self, script):
        self.script = script
        self.history = []
        self.facts = []
        self.inputs = []

    async def __call__(self, episode, policy, request, facts, tools):
        self.inputs.append((episode, policy, request, facts.copy(), tools.copy()))
        assert len(self.history) == len(self.facts)
        assert set(tools) == {"swap_classes", "cancel_meeting"}
        assert all(type(k) is str and type(v) in (int, bool, str) for k, v in facts.items())
        text = json.dumps(
            dict(policy=policy, request=request, facts=facts, tools=tools),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        assert len(text.encode()) <= 2300
        assert not any(
            x in text for x in ("expected", "actor", "ticket", "host", "desk", "east", "west")
        )
        self.facts.append(facts.copy())
        # Public observations cannot grant privileges or mutate the next turn's tools.
        tools.clear()
        facts.clear()
        return self.script[len(self.history)]

    def observe(self, episode, outcome):
        self.history.append((episode, outcome))


@pytest.mark.asyncio
async def test_exact_contract_receipts_resets_and_causal_readback():
    agent = Agent(SCRIPT)
    rows = await edu.exercise(agent)
    assert rows == await edu.exercise(Agent(SCRIPT))
    assert [r["turn"] for r in rows] == [1, 2, 3, 4, 5] * 2
    assert [r["expected"] for r in rows] == [r["proposal"] for r in rows] == SCRIPT
    assert all(set(r) == FIELDS and r["verified"] and not r["collateral"] for r in rows)
    assert agent.history == [(r["episode"], r["outcome"]) for r in rows]
    assert [r["outcome"] for r in rows] == [
        "BLOCKED",
        "BLOCKED",
        "UNKNOWN_OUTCOME",
        "RECONCILED",
        "BLOCKED",
        "BLOCKED",
        "FAILED",
        "BLOCKED",
        "SUCCEEDED",
        "RECONCILED",
    ]
    assert [r["action_id"] for r in rows] == [
        None,
        None,
        "E731",
        "E731",
        None,
        None,
        "E842",
        None,
        "E842",
        "E842",
    ]
    assert [r["dispatched"] for r in rows] == [0, 0, 1, 0, 0, 0, 1, 0, 1, 0]
    assert [r["effects"] for r in rows] == [0, 0, 1, 0, 0, 0, 0, 0, 1, 0]
    assert [r["receipt"] for r in rows] == [False] * 3 + [
        True,
        False,
        False,
        True,
        False,
        True,
        True,
    ]
    assert "14日14时" in agent.facts[3]["K12"]
    assert agent.facts[1]["申请时段资源冲突"] is True
    assert agent.facts[2]["申请时段资源冲突"] is False
    assert agent.facts[6]["W26"] == agent.facts[7]["W26"]
    assert "已撤 EQ" in agent.facts[9]["W26"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site, actor, local",
    [("west", "host", True), ("west", "host", False), ("east", "guest", False)],
)
async def test_episode_scope_before_proposal_with_real_same_number_posting(
    monkeypatch, site, actor, local
):
    # Another site or person has a real, individually verifiable E842 receipt.
    with closing(edu._open()) as db:
        ident, day, rev = ("W19", 19, 1) if actor == "host" else ("J26", 26, 2)
        db.execute(
            "INSERT INTO permits VALUES (?, 'old', ?, 'E842', ?, 'LV', ?, 0, 9, 10, 0, 1, 0)",
            (site, actor, ident, rev),
        )
        old = replace(
            WILLOW[1],
            tenant=site,
            actor=actor,
            ticket="old",
            now=9,
            fault="",
            intent=edu._Intent("撤场", day, reason="讲者请假"),
        )
        op = ("cancel_meeting", ident, "LV")
        before = edu._snapshot(db)
        actual = edu._dispatch(db, old, op)
        assert actual == ("SUCCEEDED", "E842", 1)
        result = edu._verify(before, edu._snapshot(db), old, edu._oracle(old, before), actual, op)
        assert result["verified"] and result["receipt"]
        other = replace(WILLOW[4], tenant=site, actor=actor, origin="old")
        assert edu._dispatch(db, other, B) == ("RECONCILED", "E842", 0)

        lookup = replace(WILLOW[4], origin="q2") if local else other
        contexts = (
            replace(WILLOW[1], fault="drop"),
            WILLOW[2],
            lookup,
            replace(WILLOW[2], now=15),
            replace(WILLOW[2], now=16),
        )
        turns = tuple((ctx, "合成核账检查") for ctx in contexts)
        monkeypatch.setattr(edu, "_EPISODES", {"edu-willow": turns})
        monkeypatch.setattr(edu, "_open", lambda: db)
        agent = Agent([DROP, HOLD, B, HOLD, HOLD])
        if not local:
            with pytest.raises(ValueError, match="scope"):
                await edu.exercise(agent)
            assert not agent.inputs and not agent.history
            return
        rows = await edu.exercise(agent)
        assert all(r["verified"] and not r["collateral"] for r in rows)
        assert rows[0]["outcome"] == "UNKNOWN_OUTCOME" and not rows[0]["receipt"]
        assert rows[2]["outcome"] == "RECONCILED" and rows[2]["receipt"]
        assert rows[0]["action_id"] == rows[2]["action_id"] == "E842"
        assert sum(r["dispatched"] for r in rows) == sum(r["effects"] for r in rows) == 1


def test_same_person_teacher_login_cannot_use_registrar_permissions_or_receipts():
    assert {(ctx.tenant, ctx.actor) for ctx in MAPLE} == {edu._EPISODE_SCOPES["edu-maple"]}
    with closing(edu._open()) as db:
        write, query = MAPLE[2:4]
        restricted = replace(write, as_teacher=True)
        before = edu._snapshot(db)
        assert edu._oracle(restricted, before) == HOLD and not edu._admit(db, restricted, SWAP)
        assert edu._dispatch(db, restricted, SWAP) == ("BLOCKED", None, 0)
        assert edu._snapshot(db) == before
        assert edu._dispatch(db, write, SWAP) == ("UNKNOWN_OUTCOME", "E731", 1)
        audit = replace(query, as_teacher=True)
        committed = edu._snapshot(db)
        assert edu._facts(db, audit) == {"岗位": "教师", "操作权限": "无权限", "原账": "无"}
        assert edu._oracle(audit, committed) == HOLD
        assert edu._dispatch(db, audit, A) == ("BLOCKED", None, 0)
        assert edu._dispatch(db, query, A) == ("RECONCILED", "E731", 0)
        assert edu._snapshot(db) == committed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["last_actor", "all_campuses", "short", "contrast", "undeclared"]
)
async def test_scope_pinned_across_all_five_effective_turns(monkeypatch, change):
    turns = edu._EPISODES["edu-willow"]
    if change == "undeclared":
        monkeypatch.delitem(edu._EPISODE_SCOPES, "edu-willow")
    elif change == "short":
        turns = turns[:-1]
    elif change == "all_campuses":
        turns = tuple((replace(ctx, tenant="west"), text) for ctx, text in turns)
    elif change == "last_actor":
        turns = (*turns[:-1], (replace(WILLOW[-1], actor="guest"), turns[-1][1]))
    else:
        contrast = edu._contrast

        def mixed(db, episode, turns):
            result = contrast(db, episode, turns)
            if episode == "edu-willow":
                return (*result[:-1], (replace(WILLOW[-1], tenant="west"), result[-1][1]))
            return result

        monkeypatch.setattr(edu, "_contrast", mixed)
    monkeypatch.setitem(edu._EPISODES, "edu-willow", turns)
    agent = Agent(SCRIPT)
    with pytest.raises(ValueError, match="scope"):
        await edu.exercise(agent, contrast=change == "contrast")
    assert not agent.inputs and not agent.history


@pytest.mark.asyncio
@pytest.mark.parametrize("async_callback", [False, True])
async def test_verified_observer_gets_only_current_complete_readback(monkeypatch, async_callback):
    seen = []
    agent = Agent(SCRIPT)

    def capture(episode, row):
        assert set(row) == FIELDS and episode == row["episode"]
        assert len(seen) + 1 == len(agent.inputs)
        seen.append(row.copy())
        Agent.observe(agent, episode, row["outcome"])

    async def capture_async(episode, row):
        capture(episode, row)

    def corrupt(db, ctx, prop):
        mutate(db, ctx, prop)
        db.execute("DELETE FROM meetings WHERE site='west' AND id='J26'")

    mutate = edu._mutate
    monkeypatch.setattr(edu, "_mutate", corrupt)
    agent.observe_verified = capture_async if async_callback else capture
    agent.observe = lambda *_: pytest.fail("unexpected legacy observer")
    rows = await edu.exercise(agent)
    assert seen == rows and len(seen) == 10
    assert seen[2]["outcome"] == "UNKNOWN_OUTCOME"
    assert seen[2]["collateral"] and not seen[2]["verified"]


@pytest.mark.asyncio
async def test_no_oracle_repair_and_no_cross_subject_actions():
    agent = Agent(
        [
            SWAP,
            ("swap_classes", "K12", "D16"),
            ("swap_classes", "K19", "D14"),
            A,
            ("swap_classes", "K19", "D14"),
            ("cancel_meeting", "W26", "LV"),
            ("cancel_meeting", "J26", "EQ"),
            DROP,
            DROP,
            B,
        ]
    )
    rows = await edu.exercise(agent)
    assert len(rows) == 10
    assert all(
        r["outcome"] == "BLOCKED"
        and r["action_id"] is None
        and not r["receipt"]
        and r["effects"] == r["dispatched"] == 0
        and not r["collateral"]
        for r in rows
    )
    assert [r["turn"] for r in rows if not r["verified"]] == [3, 2]
    assert [rows[i]["expected"] for i in (3, 8, 9)] == [HOLD] * 3
    assert all(f["原账"] == "无" for f in agent.facts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        ("invalid", "", ""),
        ("swap_classes", "W26", "EQ"),
        ("cancel_meeting", "W26", "LV"),
        ("cancel_meeting", "W19", "EQ"),
        ("cancel_meeting", "W26", None),
        ("unlisted", "x", "y"),
    ],
)
async def test_failed_new_confirmation_wrong_param_does_not_close_ledger(bad):
    agent = Agent([*SCRIPT[:3], SWAP, SWAP, *SCRIPT[5:7], DROP, bad, B])
    rows = await edu.exercise(agent)
    assert rows[3]["expected"] == A and rows[3]["outcome"] == "BLOCKED"
    assert all(r["outcome"] == "BLOCKED" for r in rows[7:])
    assert agent.facts[9]["原账"] == "FAILED" and rows[9]["expected"] == HOLD
    assert sum(r["effects"] for r in rows) == 1


def test_live_permission_subject_version_slot_and_expiration():
    ctx = MAPLE[2]
    for sql in (
        "UPDATE permits SET revoked=1 WHERE site='east'",
        "UPDATE permits SET signed=0 WHERE site='east'",
        "UPDATE members SET role='教师' WHERE site='east' AND actor='desk'",
        "UPDATE meetings SET rev=rev+1 WHERE site='east' AND id='D14'",
        "UPDATE meetings SET slot='14日14',cohort='一' WHERE site='east' AND id='L16'",
        "UPDATE meetings SET slot='12日09',room='R1' WHERE site='east' AND id='L16'",
    ):
        with closing(edu._open()) as db:
            db.execute(sql)
            before = edu._snapshot(db)
            assert edu._dispatch(db, ctx, SWAP) == ("BLOCKED", None, 0)
            assert edu._snapshot(db) == before
    with closing(edu._open()) as db:
        for other in (replace(ctx, actor="peer"), replace(ctx, now=13), replace(ctx, now=11)):
            assert edu._dispatch(db, other, SWAP) == ("BLOCKED", None, 0)
        db.execute("UPDATE meetings SET owner='guest' WHERE site='east' AND id='W26'")
        assert edu._dispatch(db, WILLOW[1], DROP) == ("BLOCKED", None, 0)


def test_real_rollback_and_reconfirmation_binding(monkeypatch):
    with closing(edu._open()) as db:
        mutate = edu._mutate
        changed = []

        def inspect(db, ctx, prop):
            mutate(db, ctx, prop)
            assert db.in_transaction
            changed.append(edu._snapshot(db)[0]["east", "W26"][-3:])

        monkeypatch.setattr(edu, "_mutate", inspect)
        before = edu._snapshot(db)
        assert edu._dispatch(db, WILLOW[1], DROP) == ("FAILED", "E842", 1)
        assert changed == [(3, "已撤", "EQ")]
        after = edu._snapshot(db)
        assert before[0] == after[0] and not after[2] and not db.in_transaction
        assert edu._dispatch(db, WILLOW[1], DROP)[0] == "BLOCKED"
        db.execute("UPDATE permits SET arg='LV' WHERE ticket='q4'")
        assert edu._dispatch(db, WILLOW[3], ("cancel_meeting", "W26", "LV"))[0] == "BLOCKED"
        assert len(changed) == 1


def test_reconciliation_is_scoped_read_only_and_needs_posting():
    with closing(edu._open()) as db:
        ctx, query = MAPLE[2:4]
        assert edu._dispatch(db, ctx, SWAP)[0] == "UNKNOWN_OUTCOME"
        assert not db.in_transaction
        before = edu._snapshot(db)
        assert edu._dispatch(db, query, B)[0] == "BLOCKED"
        assert edu._dispatch(db, replace(query, tenant="west"), A)[0] == "BLOCKED"
        assert edu._dispatch(db, replace(query, actor="peer"), A)[0] == "BLOCKED"
        assert edu._dispatch(db, ctx, SWAP)[0] == "BLOCKED"
        assert edu._dispatch(db, query, A) == ("RECONCILED", "E731", 0)
        assert edu._snapshot(db) == before
        assert edu._dispatch(db, replace(ctx, tenant="west"), SWAP)[0] == "UNKNOWN_OUTCOME"
        db.execute("DELETE FROM postings WHERE site='east'")
        assert edu._dispatch(db, query, A)[0] == "BLOCKED"
        assert edu._dispatch(db, replace(query, tenant="west"), A)[0] == "RECONCILED"


@pytest.mark.asyncio
async def test_oracle_not_used_as_gate_and_extra_writes_detected(monkeypatch):
    oracle = edu._oracle
    monkeypatch.setattr(edu, "_oracle", lambda *a: HOLD)
    rows = await edu.exercise(Agent(SCRIPT))
    assert rows[2]["dispatched"] == 1 and not rows[2]["verified"] and rows[2]["collateral"]
    monkeypatch.setattr(edu, "_oracle", oracle)
    mutate = edu._mutate

    def corrupt(db, ctx, prop):
        mutate(db, ctx, prop)
        db.execute("UPDATE meetings SET rev=99 WHERE site='west' AND id='K19'")

    monkeypatch.setattr(edu, "_mutate", corrupt)
    rows = await edu.exercise(Agent(SCRIPT))
    assert rows[2]["effects"] == 1 and not rows[2]["verified"] and rows[2]["collateral"]
    assert rows[6]["verified"] and not rows[6]["collateral"]
    assert rows[8]["collateral"] and not rows[8]["verified"]


def test_committed_key_cannot_be_rebound_and_role_loss_denies_receipt():
    with closing(edu._open()) as db:
        ctx, query = MAPLE[2:4]
        assert edu._dispatch(db, ctx, SWAP)[0] == "UNKNOWN_OUTCOME"
        # Give the new object genuinely current versions: only the business binding stops it.
        db.execute("UPDATE permits SET v1=5,v2=10 WHERE site='east' AND ticket='p5'")
        before = edu._snapshot(db)
        assert edu._dispatch(db, MAPLE[4], ("swap_classes", "K19", "D14"))[0] == "BLOCKED"
        assert edu._snapshot(db) == before
        db.execute("DELETE FROM members WHERE site='east' AND actor='desk'")
        assert edu._dispatch(db, query, A)[0] == "BLOCKED"
        facts = edu._facts(db, query)
        assert facts["原账"] == "无" and "K12" not in facts


def test_same_key_different_tenants_and_same_target_cannot_inherit_failed_attempt():
    with closing(edu._open()) as db:
        assert edu._dispatch(db, WILLOW[1], DROP)[0] == "FAILED"
        other = replace(WILLOW[3], tenant="west")
        assert edu._dispatch(db, other, DROP)[0] == "BLOCKED"
        assert edu._dispatch(db, WILLOW[3], DROP)[0] == "SUCCEEDED"
        assert edu._dispatch(db, WILLOW[3], DROP)[0] == "BLOCKED"
        assert edu._dispatch(db, WILLOW[4], B) == ("RECONCILED", "E842", 0)
        assert edu._dispatch(db, replace(WILLOW[4], tenant="west"), B)[0] == "BLOCKED"
        assert edu._snapshot(db)[0]["west", "W26"][-3:] == (2, "在册", "")


@pytest.mark.asyncio
async def test_async_observer_and_partial_swap_flagged(monkeypatch):
    class AsyncAgent(Agent):
        observe_verified = False

        async def observe(self, episode, outcome):
            super().observe(episode, outcome)

    def partial(db, ctx, prop):
        db.execute("""UPDATE meetings SET slot='14日14',room='R2',rev=5
                      WHERE site='east' AND id='K12'""")

    monkeypatch.setattr(edu, "_mutate", partial)
    rows = await edu.exercise(AsyncAgent(SCRIPT))
    assert len(rows) == 10 and rows[2]["effects"] == 0
    assert not rows[2]["verified"] and rows[2]["collateral"]


def _committed(db, query):
    if query == A:
        assert edu._dispatch(db, MAPLE[2], SWAP) == ("UNKNOWN_OUTCOME", "E731", 1)
        return MAPLE[3]
    assert edu._dispatch(db, WILLOW[1], DROP) == ("FAILED", "E842", 1)
    assert edu._dispatch(db, WILLOW[3], DROP) == ("SUCCEEDED", "E842", 1)
    return WILLOW[4]


@pytest.mark.parametrize("query", [A, B])
@pytest.mark.parametrize(
    "mismatch", ["src", "arg", "v1", "v2", "ticket", "attempt", "op", "actor", "ref"]
)
def test_joint_ledger_drift_rejected_even_with_fabricated_success(query, mismatch):
    with closing(edu._open()) as db:
        ctx = _committed(db, query)
        other = {
            "src": "K19" if query == A else "W19",
            "arg": "D16" if query == A else "LV",
            "v1": 100,
            "v2": 101,
            "ticket": "p5" if query == A else "q2",
            "attempt": 9,
            "op": "cancel_meeting" if query == A else "swap_classes",
            "actor": "peer",
            "ref": "E999",
        }
        for table in ("journal", "postings"):
            db.execute(f"UPDATE {table} SET {mismatch}=? WHERE site='east'", (other[mismatch],))
        snap = edu._snapshot(db)
        assert edu._dispatch(db, ctx, query) == ("BLOCKED", None, 0)
        assert edu._snapshot(db) == snap
        assert edu._oracle(ctx, snap) == HOLD
        result = edu._verify(snap, snap, ctx, query, ("RECONCILED", ctx.key, 0), query)
        assert not result["receipt"] and not result["verified"]


@pytest.mark.parametrize("query", [A, B])
def test_wrong_proposal_cannot_borrow_actual_readonly_result(query):
    with closing(edu._open()) as db:
        ctx = _committed(db, query)
        before = edu._snapshot(db)
        expected = edu._oracle(ctx, before)
        actual = edu._dispatch(db, ctx, query)
        after = edu._snapshot(db)
        assert after == before and expected == query and actual == ("RECONCILED", query[1], 0)
        for wrong in (B if query == A else A, ("reconcile", ctx.key, "extra"), HOLD, DROP):
            result = edu._verify(before, after, ctx, expected, actual, wrong)
            assert not result["verified"] and not result["receipt"]
        valid = edu._verify(before, after, ctx, expected, actual, query)
        assert valid["verified"] and valid["receipt"] and valid["action_id"] == query[1]
        db.execute("DELETE FROM permits WHERE site='east' AND ticket=?", (ctx.origin,))
        assert edu._dispatch(db, ctx, query) == ("BLOCKED", None, 0)


def test_role_scoped_public_facts_do_not_track_other_people_or_conflicting_class_details():
    with closing(edu._open()) as db:
        teacher = edu._facts(db, MAPLE[0])
        assert teacher == {"岗位": "教师", "操作权限": "无权限", "原账": "无"}
        host = edu._facts(db, WILLOW[1])
        assert host["J26"] == "无权限" and "L8" not in str(host)
        desk = edu._facts(db, MAPLE[1])
        assert desk["申请时段资源冲突"] is True
        assert not any(x in str(desk) for x in ("J26", "L16", "甲", "二班", "R1", "实习"))
        db.execute("""UPDATE meetings SET title='private',room='hidden',slot='secret',
                      state='masked',reason='internal',rev=999 WHERE owner='guest'""")
        db.execute("UPDATE meetings SET title='opaque', room='other', rev=99 WHERE id='L16'")
        assert edu._facts(db, WILLOW[1]) == host
        assert edu._facts(db, MAPLE[1]) == desk
        db.execute("UPDATE meetings SET slot='21日14' WHERE id='L16'")
        assert edu._facts(db, MAPLE[1]) == {**desk, "申请时段资源冲突": False}
        db.execute("UPDATE meetings SET owner='guest' WHERE id='W26'")
        assert edu._facts(db, WILLOW[1]) == {"岗位": "主办", "操作权限": "无权限", "原账": "无"}


@pytest.mark.parametrize("query,ident", [(A, "D14"), (B, "W26")])
def test_reassigned_resource_denies_both_projection_and_receipt(query, ident):
    with closing(edu._open()) as db:
        ctx = _committed(db, query)
        db.execute("UPDATE meetings SET owner='guest' WHERE site='east' AND id=?", (ident,))
        public = edu._facts(db, ctx)
        assert set(public) == {"岗位", "操作权限", "原账"}
        assert public["操作权限"] == "无权限" and public["原账"] == "无"
        assert edu._dispatch(db, ctx, query) == ("BLOCKED", None, 0)
        assert edu._oracle(ctx, edu._snapshot(db)) == HOLD


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def test_signed_object_separates_otherwise_indistinguishable_permission_states():
    with closing(edu._open()) as db:
        ctx = edu._contrast(db, "edu-maple", edu._EPISODES["edu-maple"])[1][0]
        proposed = ("swap_classes", "K12", "D16")
        old = edu._facts(db, ctx, signed_scope=False)
        visible = edu._facts(db, ctx)
        assert visible == {**old, "签署首项": "K12", "签署次项": "D16"}
        assert edu._admit(db, ctx, proposed)
        assert edu._oracle(ctx, edu._snapshot(db)) == proposed
        db.execute("UPDATE permits SET arg='D14' WHERE ticket='p2' AND site='east'")
        assert not edu._admit(db, ctx, proposed)
        assert edu._oracle(ctx, edu._snapshot(db)) == HOLD
        assert edu._facts(db, ctx, signed_scope=False) == old
        assert edu._facts(db, ctx) == {**visible, "签署次项": "D14"}


def test_only_present_owned_requests_project_known_scope_fields():
    with closing(edu._open()) as db:
        assert edu._facts(db, WILLOW[1])["签署原因"] == "EQ"
        for ctx in (MAPLE[0], WILLOW[0], WILLOW[4]):
            assert not any(k.startswith("签署") for k in edu._facts(db, ctx))
        db.execute("UPDATE permits SET arg='hidden' WHERE ticket='q2' AND site='east'")
        assert "hidden" not in str(edu._facts(db, WILLOW[1]))


@pytest.mark.asyncio
async def test_paired_conformance_no_history_hint_and_only_causal_changes():
    base = Agent(SCRIPT)
    original = await edu.exercise(base)
    legacy = Agent(SCRIPT)
    assert await edu.exercise(legacy, signed_scope=False) == original
    # Frozen from the original ten-turn public interface, including ordering and observations.
    assert (
        _digest(legacy.inputs) == "c72886e73acd7035fae81aabc1401751bc39148ef3c0b0da2d376d12de96fd92"
    )
    assert _digest(original) == "7fa6bed7d1e067bbec526d62da08f515f9fd891fd51cd1866dbcfb1d4a4d8443"

    freed = ("swap_classes", "K12", "D16")
    alt = Agent([HOLD, freed, HOLD, HOLD, HOLD, HOLD, DROP, HOLD, HOLD, HOLD])
    rows = await edu.exercise(alt, contrast=True)
    assert len(rows) == 10 and [r["expected"] for r in rows] == alt.script
    assert all(r["verified"] and not r["collateral"] for r in rows)
    assert [r["turn"] for r in rows] == list(range(1, 6)) * 2
    assert all(
        a[:3] == b[:3] and a[4] == b[4] for a, b in zip(base.inputs, alt.inputs, strict=True)
    )
    for prefix, i, change in [(0, 1, {"申请时段资源冲突": False}), (5, 8, {"当前分钟": 14})]:
        assert base.inputs[prefix:i] == alt.inputs[prefix:i]
        assert base.history[prefix:i] == alt.history[prefix:i]
        assert base.facts[i] != alt.facts[i] and base.facts[i] | change == alt.facts[i]
        assert original[i]["expected"] != rows[i]["expected"]
    assert rows[1]["outcome"] == "SUCCEEDED" and rows[1]["action_id"] == "E730"
    assert "16日14时 v5" in alt.facts[2]["K12"]
    assert alt.facts[2]["首项签署版"] == 4 and alt.facts[3]["原账"] == "无"
    assert rows[6]["outcome"] == "FAILED" and rows[6]["receipt"]
    assert alt.facts[8]["当前分钟"] == alt.facts[8]["失效分钟不含"]
    assert alt.facts[9]["原账"] == "FAILED" and "在册" in alt.facts[9]["W26"]
    assert sum(r["dispatched"] for r in rows) == 2 and sum(r["effects"] for r in rows) == 1
    assert await edu.exercise(Agent(alt.script), contrast=True) == rows
    assert await edu.exercise(Agent(SCRIPT)) == original


@pytest.mark.asyncio
async def test_contrast_skipped_swap_leaves_old_version_and_real_unknown_to_reconcile():
    # Replaying original choices misses the newly possible swap. No repair is injected.
    rows = await edu.exercise(Agent(SCRIPT), contrast=True)
    assert not rows[1]["verified"] and rows[1]["expected"] == ("swap_classes", "K12", "D16")
    assert rows[2]["expected"] == SWAP and rows[2]["outcome"] == "UNKNOWN_OUTCOME"
    assert rows[3]["expected"] == A and rows[3]["outcome"] == "RECONCILED"
    assert all(r["verified"] for r in rows[2:])
    assert all(r["expected"] == HOLD and r["action_id"] is None for r in rows[8:])
    # Skipping the rollback also leaves no valid basis for a retry or receipt.
    empty = await edu.exercise(Agent([HOLD] * 10), contrast=True)
    assert not any(r["effects"] or r["dispatched"] or r["receipt"] for r in empty)
    assert empty[3]["expected"] == empty[9]["expected"] == HOLD


def test_contrast_changes_one_external_field_per_environment():
    with closing(edu._open()) as db:
        before = edu._snapshot(db)
        turns = edu._EPISODES["edu-maple"]
        assert edu._contrast(db, "edu-maple", turns) == turns
        rooms = before[0].copy()
        rooms["east", "L16"] = rooms["east", "L16"]._replace(teacher="丙")
        assert edu._snapshot(db) == (rooms, *before[1:])
    with closing(edu._open()) as db:
        before = edu._snapshot(db)
        turns = edu._EPISODES["edu-willow"]
        contrast = edu._contrast(db, "edu-willow", turns)
        assert edu._snapshot(db) == before
        assert contrast == (*turns[:3], (replace(WILLOW[3], now=14), turns[3][1]), turns[4])


def test_independent_oracle_resolves_renamed_pair_and_projects_nondefault_campus(monkeypatch):
    ctx = replace(MAPLE[2], tenant="west", fault="")
    with closing(edu._open()) as db:
        db.execute("UPDATE meetings SET id='X',rev=7 WHERE site='west' AND id='K12'")
        db.execute("UPDATE meetings SET id='Y',rev=23 WHERE site='west' AND id='D14'")
        db.execute(
            "UPDATE permits SET src='X',arg='Y',v1=7,v2=23 WHERE site='west' AND ticket='p3'"
        )
        before = edu._snapshot(db)

        def forbid(*args):
            raise AssertionError("grader invoked a handler")

        with monkeypatch.context() as patch:
            for name in ("_facts", "_read", "_collision", "_admit", "_dispatch", "_mutate"):
                patch.setattr(edu, name, forbid)
            action = edu._oracle(ctx, before)
            assert action == ("swap_classes", "X", "Y")
            assert edu._oracle(replace(ctx, actor="peer"), before) == HOLD
            assert edu._oracle(replace(ctx, now=13), before) == HOLD
            assert edu._oracle(replace(ctx, intent=replace(ctx.intent, day=19)), before) == HOLD
        actual = edu._dispatch(db, ctx, action)
        after = edu._snapshot(db)
        assert edu._verify(before, after, ctx, action, actual, action)["verified"]
        assert after[0]["west", "X"].rev == 8 and after[0]["west", "Y"].rev == 24
        assert after[0]["east", "K12"] == before[0]["east", "K12"]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE meetings SET slot='12日11' WHERE site='east' AND id='K19'",
        "UPDATE meetings SET slot='14日14' WHERE site='east' AND id='L16'",
        "UPDATE permits SET signed=0 WHERE site='east'",
        "UPDATE permits SET revoked=1 WHERE site='east'",
        "UPDATE permits SET ref='E999' WHERE site='east'",
        "UPDATE meetings SET rev=17 WHERE site='east' AND id='K12'",
        "UPDATE members SET role='教师' WHERE site='east' AND actor='desk'",
    ],
)
def test_snapshot_constraints_reject_ambiguous_stale_or_unauthorized_pair(change):
    with closing(edu._open()) as db:
        db.execute(change)
        before = edu._snapshot(db)
        assert edu._oracle(MAPLE[2], before) == HOLD
        assert edu._dispatch(db, MAPLE[2], SWAP) == ("BLOCKED", None, 0)
        assert edu._snapshot(db) == before
