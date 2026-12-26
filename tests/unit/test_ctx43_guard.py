"""Synthetic inputs only. Exercise restart using an independent SQLite backup."""

import asyncio
from dataclasses import replace

import pytest

from scripts.ctx43_guard import Guard, GuardError, Snapshot, SnapshotStore
from scripts.ctx43_trace import Scope


@pytest.fixture
def setup():
    scope = Scope("ws", "actor", "thread", "run", "snap", b"private-key")
    events = [
        {"id": f"e{i}", "kind": kind, "text": f"private history {i}"}
        for i, kind in enumerate(("user", "memory", "policy", "state", "source"), 1)
    ]
    snap = Snapshot(scope, 1, {e["id"]: "v1" for e in events}, "lease-a", events)
    args = dict(scope=scope, epoch=1, lease="lease-a", policy="state@1", question="问", target="A")
    auth = [snap]
    store = SnapshotStore()
    try:
        yield store, auth, Guard(store, lambda _: auth[0]), args
    finally:
        store.close()


def subset(events):
    return events[:1] + events[2:]


def select(guard, args, generate=subset):
    return asyncio.run(guard.select(**args, generate=generate))


def test_restart_and_no_plaintext(setup):
    store, auth, guard, args = setup
    first = select(guard, args)
    assert not first.cached
    first.events[0]["text"] = "mutation"
    hit = select(guard, args, None)
    assert hit.cached and hit.events == subset(auth[0].events)
    assert first.checkpoint == hit.checkpoint
    dump = "\n".join(store._db.iterdump())
    assert all(v not in dump for v in ("private history", "问", "lease-a", "state@", "actor"))
    fresh = SnapshotStore()
    try:
        store._db.backup(fresh._db)
        store.close()
        restarted = Guard(fresh, lambda _: auth[0])
        assert restarted.restore(**args, checkpoint=hit.checkpoint) == hit
        auth[0] = None
        with pytest.raises(GuardError):
            restarted.restore(**args, checkpoint=hit.checkpoint)
    finally:
        fresh.close()


@pytest.mark.parametrize("field", ["workspace", "actor", "thread", "run", "snapshot", "secret"])
def test_scope_isolation_even_with_equal_material(setup, field):
    _, auth, guard, args = setup
    token = select(guard, args).checkpoint
    other = replace(args["scope"], **{field: b"other" if field == "secret" else "other"})
    args["scope"] = other
    with pytest.raises(GuardError):
        select(guard, args, lambda _: pytest.fail("wrong identity"))
    auth[0] = replace(auth[0], scope=other)
    with pytest.raises(GuardError):
        guard.restore(**args, checkpoint=token)
    assert not select(guard, args).cached


@pytest.mark.parametrize("field", ["policy", "question", "target", "epoch", "lease"])
def test_cache_key_and_supersession(setup, field):
    _, auth, guard, args = setup
    token = select(guard, args).checkpoint
    changed = {field: 2 if field == "epoch" else "new"}
    other = args | changed
    if field in ("epoch", "lease"):
        auth[0] = replace(auth[0], **changed)
        with pytest.raises(GuardError):
            select(guard, args)
    with pytest.raises(GuardError):
        guard.restore(**other, checkpoint=token)
    assert not select(guard, other).cached
    with pytest.raises(GuardError):
        guard.restore(**args, checkpoint=token)


@pytest.mark.parametrize("drift", ["text", "revision", "removed", "order", "kind", "missing"])
def test_immutable_manifest_including_unselected_source(setup, drift):
    _, auth, guard, args = setup
    token = select(guard, args).checkpoint
    events, versions = auth[0].events, auth[0].versions
    if drift == "revision":
        versions["e2"] = "v2"
    elif drift == "missing":
        del versions["e2"]
    elif drift == "removed":
        events.pop(1)
        del versions["e2"]
    elif drift == "order":
        events.reverse()
    else:
        events[1][drift] = "source"
    with pytest.raises(GuardError):
        guard.restore(**args, checkpoint=token)
    with pytest.raises(GuardError):
        select(guard, args, lambda _: pytest.fail("drift dispatched"))


def test_tampering(setup):
    store, _, guard, args = setup
    token = select(guard, args).checkpoint
    with pytest.raises(GuardError):
        guard.restore(**args, checkpoint=token + "0")
    with store._db:
        store._db.execute("UPDATE heads SET pointers='[1]'")
    with pytest.raises(GuardError):
        select(guard, args)
    with pytest.raises(GuardError):
        guard.restore(**args, checkpoint=token)


@pytest.mark.parametrize("mode", ["edit", "remove", "reorder", "duplicate", "invent"])
def test_reject_invalid_generation_and_release_claim(setup, mode):
    _, _, guard, args = setup

    def bad(events):
        if mode == "edit":
            events[1]["text"] = "invented"
        elif mode == "remove":
            events.pop(0)
        elif mode == "reorder":
            events.reverse()
        elif mode == "duplicate":
            events.append(events[0])
        else:
            events.append(dict(events[0], id="e90"))
        return events

    with pytest.raises(GuardError):
        select(guard, args, bad)
    assert not select(guard, args).cached


@pytest.mark.parametrize("hit", [False, True])
def test_revoke_on_second_read_before_dispatch_or_hit(setup, hit):
    store, auth, guard, args = setup
    if hit:
        select(guard, args)
    reads = iter((auth[0], None))
    guard = Guard(store, lambda _: next(reads))
    with pytest.raises(GuardError):
        select(guard, args, lambda _: pytest.fail("late generation"))


@pytest.mark.parametrize("cause", ["revoked", "revision", "epoch", "lease"])
def test_mid_generation_fence(setup, cause):
    store, auth, guard, args = setup

    async def generate(events):
        if cause == "revoked":
            auth[0] = None
        elif cause == "revision":
            auth[0].versions["e1"] = 2
        else:
            auth[0] = replace(auth[0], **{cause: 2 if cause == "epoch" else "lease-b"})
        return events

    with pytest.raises(GuardError):
        select(guard, args, generate)
    for table in ("claims", "heads"):
        assert not store._db.execute(f"SELECT 1 FROM {table}").fetchall()


def test_overlapping_generation_and_stale_owner(setup):
    store, auth, guard, args = setup
    successor = Guard(store, lambda _: auth[0])

    async def run():
        paused = asyncio.Event()
        release = asyncio.Event()

        async def delayed(events):
            paused.set()
            await release.wait()
            return events

        old = asyncio.create_task(guard.select(**args, generate=delayed))
        await paused.wait()
        with pytest.raises(GuardError):
            await successor.select(**args, generate=lambda _: pytest.fail("duplicate"))
        auth[0] = replace(auth[0], lease="lease-b")
        fresh = args | {"lease": "lease-b"}
        committed = await successor.select(**fresh, generate=subset)
        release.set()
        with pytest.raises(GuardError):
            await old
        restored = successor.restore(**fresh, checkpoint=committed.checkpoint)
        assert restored.events == subset(auth[0].events)

    asyncio.run(run())


def test_timeout_does_not_publish_or_retry(setup):
    _, _, guard, args = setup
    attempts = []

    async def timeout(events):
        attempts.append(1)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        select(guard, args, timeout)
    with pytest.raises(GuardError):
        select(guard, args, None)
    assert attempts == [1]
    assert not select(guard, args).cached
