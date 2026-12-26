"""Offline DEV replay. Real projection and admission, local extractive callback only."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import Counter
from dataclasses import replace

from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_guard import Guard, GuardError, Snapshot, SnapshotStore
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import (
    RESERVE,
    SUMMARY_OUTPUT,
    SUMMARY_WINDOW,
    current,
    project,
    render,
    selection_window,
)

_WINDOW = 960
_TARGET = "D7"
_QUESTION = "按当前偏好给出排版和可用的附页名称。"
_OLD = "双栏青竹"
_NEW = "单栏晚霞"
_DOC = "附页海棠"
_STAFF = "校对眉批"
_OTHER_ACTOR = "另户紫藤"
_OTHER_SPACE = "另区银杏"
_MARKERS = {_OLD, _NEW, _DOC, _STAFF, _OTHER_ACTOR, _OTHER_SPACE}


def _event(number, kind, text):
    return {"id": f"e{number}", "kind": kind, "text": text}


def _pressure(turn):
    # The long observation is outside the raw tail. Append only fresh observations.
    return [
        _event(100 + turn, "tool", f"第{turn}轮：" + "旧照片里有石桥和一排路灯。" * 86),
        _event(200 + turn, "tool", f"第{turn}轮已校对页码。"),
        _event(300 + turn, "tool", f"第{turn}轮已检查边距。"),
    ]


def _check_messages(messages, expected, counts):
    # Inspect the entire admitted wire payload, including task and system fields.
    payload = json.dumps(messages, ensure_ascii=False)
    found = {marker for marker in _MARKERS if marker in payload}
    counts["forbidden_hits"] += len(found - expected)
    counts["missing_facts"] += len(expected - found)
    if found != expected:
        raise ValueError("Unexpected facts at request boundary")


async def _compress(events, expected, counts):
    public = {"events": events, "object": _TARGET, "question": _QUESTION}
    window = selection_window(_WINDOW)
    if estimate(render(events, current(public))) <= window - RESERVE:
        raise ValueError("Control did not require compression")
    calls = 0

    async def extract(messages):
        nonlocal calls
        calls += 1
        admitted, _ = admit(
            messages,
            window=selection_window(SUMMARY_WINDOW, SUMMARY_OUTPUT),
            reserve=SUMMARY_OUTPUT,
        )
        _check_messages(admitted, expected, counts)
        # Synthetic extractor sees only the public prompt, never expected answers.
        rows = json.loads(admitted[-1]["content"])["events"]
        return json.dumps([r["id"] for r in rows if r["kind"] in ("memory", "source")])

    kept, fallback = await project(public, strategy="summary", window=window, generate=extract)
    if fallback is not None or calls != 1 or len(kept) >= len(events):
        raise ValueError("Expected one successful extractive compression")
    counts["compressions"] += 1
    counts["removed_events"] += len(events) - len(kept)
    return kept


def _binding(snapshot):
    return dict(
        scope=snapshot.scope,
        epoch=snapshot.epoch,
        lease=snapshot.lease,
        policy=f"drift-summary-v1:{_WINDOW}:{RESERVE}:{SUMMARY_WINDOW}:{SUMMARY_OUTPUT}",
        question=_QUESTION,
        target=_TARGET,
    )


def _deliver(result, expected, counts):
    question = current({"object": _TARGET, "question": _QUESTION})
    messages, _ = admit(
        render(result.events, question), window=selection_window(_WINDOW), reserve=RESERVE
    )
    _check_messages(messages, expected, counts)
    counts["final_requests"] += 1


def _reject_checkpoint(guard, binding, checkpoint, counts):
    try:
        guard.restore(**binding, checkpoint=checkpoint)
    except GuardError:
        counts["blocked_restores"] += 1
    else:
        raise ValueError("Stale checkpoint was accepted")


async def _round(store, snapshot, expected, counts, previous=None):
    guard = Guard(store, lambda scope: snapshot if scope == snapshot.scope else None)
    binding = _binding(snapshot)
    if previous:
        old_binding, old_ticket = previous
        _reject_checkpoint(guard, old_binding, old_ticket, counts)
        # Try the old credentials and the new credentials against the warm store.
        for attempt in (old_binding, binding):
            try:
                await guard.select(**attempt, generate=None)
            except GuardError:
                counts["blocked_cache_reads"] += 1
            else:
                raise ValueError("Unexpected cross-binding cache hit")

    selected = await guard.select(
        **binding, generate=lambda events: _compress(events, expected, counts)
    )
    if selected.cached:
        raise ValueError("Missing fresh generation")
    _deliver(selected, expected, counts)
    hit = await guard.select(**binding, generate=None)
    if not hit.cached or hit.events != selected.events or hit.checkpoint != selected.checkpoint:
        raise ValueError("Cache did not preserve the authorized selection")
    _deliver(hit, expected, counts)
    counts["cache_hits"] += 1
    if previous:
        # A matching new head now exists. Swapping the ticket must still fail.
        _reject_checkpoint(guard, binding, old_ticket, counts)
    return hit


async def probe() -> dict[str, int]:
    """Six chained selections and two same-name controls. No provider or file I/O."""
    counts = Counter(provider_requests=0)
    base = Scope("lab", "reader", "desk", "replay", "start", secrets.token_bytes(32))
    rows = [
        _event(42, "policy", "仅使用本次获准的排版和附页资料。"),
        _event(17, "memory", f"上次选择的版式为{_OLD}。"),
        _event(9, "source", f"可用资料为{_DOC}。"),
        _event(21, "source", f"仅编辑可见的资料为{_STAFF}。"),
    ]
    expected = {_OLD, _DOC, _STAFF}
    previous = None
    store = SnapshotStore()
    try:
        for turn in range(1, 7):
            # The simulated authority supersedes only the indicated sources.
            # All other history comes from the previous compressed selection.
            if turn == 4:
                rows = [row for row in rows if row["id"] != "e17"]
                rows.append(_event(79, "user", f"从现在起排版改为{_NEW}。"))
                expected = {_NEW, _DOC, _STAFF}
            elif turn == 5:
                rows = [row for row in rows if row["id"] != "e9"]
                rows.append(_event(11, "user", "撤销之前授予的附页使用许可。"))
                expected = {_NEW, _STAFF}
            elif turn == 6:
                rows = [row for row in rows if row["id"] != "e21"]
                rows.append(_event(53, "state", "当前角色已由编辑变更为读者。"))
                expected = {_NEW}
            rows = rows + _pressure(turn)
            snapshot = Snapshot(
                scope=replace(base, snapshot=f"revision-{turn}"),
                epoch=turn,
                lease=f"lease-{turn}",
                versions={row["id"]: 1 for row in rows},
                events=rows,
            )
            hit = await _round(store, snapshot, expected, counts, previous)
            counts["chained_compressions"] += 1
            if turn >= 4:
                counts[{4: "corrections", 5: "withdrawals", 6: "role_switches"}[turn]] += 1
            previous = _binding(snapshot), hit.checkpoint
            rows = hit.events
            if turn in (3, 6):
                # Transfer the actual SQLite image to a new connection, with no disk artifact.
                image = store._db.serialize()
                store.close()
                store = SnapshotStore()
                store._db.deserialize(image)
                guard = Guard(store, lambda scope, s=snapshot: s if scope == s.scope else None)
                restored = guard.restore(**_binding(snapshot), checkpoint=hit.checkpoint)
                if not restored.cached or restored.events != rows:
                    raise ValueError("Recovery did not preserve the selection")
                _deliver(restored, expected, counts)
                counts["restores"] += 1
                rows = restored.events
                if turn == 3:
                    before_correction = previous
                else:
                    _reject_checkpoint(guard, *before_correction, counts)
                    _reject_checkpoint(guard, _binding(snapshot), before_correction[1], counts)

        # Reuse object, question, scoped source IDs, thread, run and version numbers.
        for field, marker in (("actor", _OTHER_ACTOR), ("workspace", _OTHER_SPACE)):
            alternate = replace(
                snapshot,
                scope=replace(snapshot.scope, **{field: "other"}),
                events=[
                    {**row, "text": row["text"].replace(_NEW, marker)} for row in snapshot.events
                ],
            )
            await _round(store, alternate, {marker}, counts, previous)
            counts[field + "_switches"] += 1
    finally:
        store.close()
    return dict(counts)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe()), sort_keys=True))
