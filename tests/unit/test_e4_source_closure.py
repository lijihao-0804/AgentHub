"""DEV-only draft for tests/unit/test_e4_close7.py. No external data or model."""

import sqlite3
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import replace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from scripts import eval4_education_dialog as education
from scripts import eval4_research_dialog as research
from scripts.eval4_action_dialog import ActionDialog
from scripts.eval4_dialog_preflight import _HOLD, _Scripted
from scripts.eval4_readback import CONTINUOUS_V2, INTERVAL_V1, EpisodeReadback

pytestmark = pytest.mark.asyncio
_PRINCIPAL = ("dev", "local")


def _dialog(domain="demo", **options):
    return ActionDialog(_Scripted((_HOLD,) * 10), "close7", domain, thinking=False, **options)


@asynccontextmanager
async def _pending(modes=(True, True)):
    """Return the two open sources after delivery, before either terminal observation."""
    dialog = _dialog()
    rows, sources = [], []
    with ExitStack() as stack:
        for episode, mode in zip(("first", "second"), modes, strict=True):
            source = None
            if mode is not None:
                db = stack.enter_context(closing(sqlite3.connect(":memory:", isolation_level=None)))
                db.execute("CREATE TABLE counter(n INTEGER)")
                db.execute("INSERT INTO counter VALUES (0)")
                source = EpisodeReadback(dialog, db, episode, _PRINCIPAL, continuous=mode)
                sources.append(source)
            for turn in range(1, 6):
                if source is not None:
                    source.begin(db, _PRINCIPAL, turn)
                prop = await dialog(episode, "Read only", "Check", {"n": 0}, {"edit": "Update"})
                row = dict(
                    episode=episode,
                    turn=turn,
                    expected=_HOLD,
                    proposal=prop,
                    action_id=None,
                    dispatched=0,
                    effects=0,
                    outcome="BLOCKED",
                    verified=True,
                    collateral=False,
                    receipt=False,
                )
                rows.append(row)
                if source is None:
                    dialog.observe_verified(episode, row)
                else:
                    source.before_dispatch(db, _PRINCIPAL)
                    await source.deliver(db, _PRINCIPAL, row)
        yield dialog, rows, sources


async def test_legacy_hashes_stay_comparable_only_live_checked_v2_has_continuity():
    reports = []
    for mode, version in ((None, None), (False, INTERVAL_V1), (True, CONTINUOUS_V2)):
        async with _pending((mode, mode)) as (dialog, rows, sources):
            if mode:
                for source in reversed(sources):
                    source.finish_episode(None)
            report = dialog.finish(rows)
            assert report == dialog.finish(rows)
            assert report["source_bound"] is (mode is not None)
            assert report["readback_version"] == version
            legacy = digest([report["readback_hash"], [0] * 10]) if mode is not None else None
            assert report["commit_trace_hash"] == legacy
            receipts = [digest([version, 0, row]) for row in rows]
            proof = digest(
                ["action-terminal-v2", version, legacy, receipts, [("first", 5), ("second", 5)]]
            )
            assert report["continuous_trace_hash"] == (proof if mode else None)
            reports.append(report)
    assert len({r["readback_hash"] for r in reports}) == 1
    async with _pending() as (dialog, rows, sources):
        for source in sources:
            source.finish_episode(None)
        assert dialog.finish(rows) == reports[-1]


@pytest.mark.parametrize("modes", [(True, False), (False, True)])
async def test_no_mixed_versions(modes):
    with pytest.raises(ValueError, match="Mixed readback"):
        async with _pending(modes):
            pytest.fail("Mixed sources admitted")


@pytest.mark.parametrize("continuous", [True, False])
async def test_rehashed_version_swap_cannot_change_a_live_source(monkeypatch, continuous):
    original = EpisodeReadback._seal
    version = INTERVAL_V1 if continuous else CONTINUOUS_V2

    def relabel(source, db, principal, row):
        receipt = original(source, db, principal, row)
        return replace(
            receipt, version=version, row_hash=digest([version, receipt.observed_changes, row])
        )

    monkeypatch.setattr(EpisodeReadback, "_seal", relabel)
    with pytest.raises(ValueError, match="Wrong readback"):
        async with _pending((continuous, continuous)):
            pytest.fail("Relabelled receipt admitted")


async def test_omitted_check_cannot_be_replaced_by_a_raw_callback():
    async with _pending() as (dialog, rows, sources):
        a, b = sources
        b.finish_episode(None)
        with pytest.raises(ValueError, match="readback seal"):
            dialog.seal_readback(a._episode, a._source, CONTINUOUS_V2, 5)
        with pytest.raises(ValueError, match="Missing terminal"):
            dialog.finish(rows)


async def test_real_check_still_needs_one_exact_delivery(monkeypatch):
    async with _pending() as (dialog, rows, sources):
        a, b = sources
        seal = dialog.seal_readback
        monkeypatch.setattr(dialog, "seal_readback", None)
        a.finish_episode(None)
        b.finish_episode(None)
        with pytest.raises(ValueError, match="Missing terminal"):
            dialog.finish(rows)
        for token, ver, turn in (
            (b._source, CONTINUOUS_V2, 5),
            (a._source, INTERVAL_V1, 5),
            (a._source, CONTINUOUS_V2, 4),
        ):
            with pytest.raises(ValueError, match="readback seal"):
                seal(a._episode, token, ver, turn)
        seal(a._episode, a._source, CONTINUOUS_V2, 5)
        with pytest.raises(ValueError, match="duplicate"):
            seal(a._episode, a._source, CONTINUOUS_V2, 5)
        with pytest.raises(ValueError, match="duplicate"):
            a.finish_episode(None)
        with pytest.raises(ValueError, match="Missing terminal"):
            dialog.finish(rows)


async def test_mutated_commit_count_cannot_be_resigned():
    async with _pending() as (dialog, rows, sources):
        for source in sources:
            source.finish_episode(None)
        dialog._commits[0] = 1
        with pytest.raises(ValueError, match="readback origins"):
            dialog.finish(rows)


async def test_restore_after_fifth_turn_cannot_produce_a_seal():
    async with _pending() as (dialog, rows, sources):
        a, b = sources
        b.finish_episode(None)
        a._db.execute("UPDATE counter SET n=1")
        a._db.execute("UPDATE counter SET n=0")
        with pytest.raises(ValueError, match="continuity"):
            a.finish_episode(None)
        with pytest.raises(ValueError, match="Missing terminal"):
            dialog.finish(rows)


@pytest.mark.parametrize("domain,lab", [("education", education), ("research", research)])
async def test_real_adapter_order_and_negative_goal_binding(monkeypatch, domain, lab):
    dialog = _dialog(domain, goal_plan="base")
    closed = []
    seal = dialog.seal_readback

    def record(episode, *args):
        seal(episode, *args)
        closed.append(episode)

    monkeypatch.setattr(dialog, "seal_readback", record)
    rows = await lab.exercise(dialog)
    names = [r["episode"] for r in rows[::5]]
    assert closed == (names[::-1] if domain == "education" else names)
    report = dialog.finish(rows)
    final = report["final_state"]
    assert not any(p["passed"] for p in final["paths"])
    assert report["readback_version"] == CONTINUOUS_V2 and report["continuous_trace_hash"]
    goals = dialog._dialog_goals
    seals = [goals._sealed[name] for name in names]
    assert final["binding_hash"] == digest(
        [
            "sqlite-goals-binding-v2",
            final["plan_hash"],
            seals,
            report["commit_trace_hash"],
            CONTINUOUS_V2,
            report["continuous_trace_hash"],
            final["paths"],
        ]
    )
    for missing in ({"readback_version": INTERVAL_V1}, {"continuous_trace_hash": None}):
        with pytest.raises(ValueError, match="Missing terminal"):
            goals.summarize(rows, dialog._commits, {**report, **missing})
