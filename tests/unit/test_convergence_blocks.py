import hashlib
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import ctx43_gateway
from scripts.ctx_block_plan import Family, freeze, init_registry
from scripts.ctx_block_transport import BlockTransport
from scripts.ctx_blocks import BlockLedger


def key(i):
    return hashlib.sha256(str(i).encode()).hexdigest()


def family(i):
    return Family(
        key(i),
        str(i % 2),
        tuple((*slot, key((i, slot))) for slot in product(range(2), range(2), range(3), range(2))),
    )


def ledger(path):
    return BlockLedger(path, manifest=key(0), requests=("a", "b", "c"), block_size=2)


def charge(batch, k):
    batch.reserve(k, input_bytes=12, max_tokens=160)


def send(batch, k):
    charge(batch, k)
    batch.dispatch(k, authorize=lambda: True)
    batch.settle(k, input_tokens=12, output_tokens=3)


def test_irreversible_revoked_and_sealed(tmp_path):
    with ledger(tmp_path) as b:
        b.expose()
        charge(b, "a")
        with pytest.raises(PermissionError):
            b.dispatch("a", authorize=lambda: False)
        with pytest.raises(ValueError):
            b.dispatch("a", authorize=lambda: True)
        assert b.status()["reserved_unsent"] == 1
        assert b.next_ids() == ()
        seal = b.seal()
        with pytest.raises(ValueError):
            b.append_late("a", digest=key(1))
    with ledger(tmp_path) as b:
        assert b.seal() == seal
        with pytest.raises(ValueError):
            b.expose()


def test_late_is_not_a_score(tmp_path):
    with ledger(tmp_path) as b:
        b.expose()
        send(b, "a")
        assert b.read_attempt(key("a"))["input_tokens"] == 12
        assert b.status()["settled_without_receipt"] == 1
    with ledger(tmp_path) as b:
        with pytest.raises(ValueError):
            charge(b, "b")
        for _ in range(2):
            assert b.score("a", passed=True, limited=False)
        with pytest.raises(ValueError):
            b.score("a", passed=False, limited=False)
        send(b, "b")
        original = b.seal()
        assert b.append_late("b", digest=key(1)) == "recorded"
        assert b.append_late("b", digest=key(1)) == "duplicate"
        assert b.append_late("b", digest=key(2)) == "conflict"
        assert b.seal() == original
        assert b.status()["passed"] == 1
        with pytest.raises(ValueError):
            b.score("b", passed=True, limited=False)


def test_stop_allows_only_already_dispatched_settlement(tmp_path):
    with ledger(tmp_path) as b:
        b.expose()
        charge(b, "a")
        b.dispatch("a", authorize=lambda: True)
        b.stop_short()
        b.settle("a", input_tokens=3, output_tokens=3)
        b.score("a", passed=False, limited=True)
        with pytest.raises(ValueError):
            charge(b, "b")
        assert not b.next_ids()
        assert b.status()["limited"] == 1
    with pytest.raises(ValueError), ledger(tmp_path):
        pass
    with ledger(tmp_path).reconcile_stopped() as recovery:
        with pytest.raises(ValueError):
            charge(recovery, "b")
        assert recovery.status()["limited"] == 1 and recovery.next_ids() == ()
        assert recovery.seal() == recovery.seal()
        assert recovery.append_late("a", digest=key(3)) == "recorded"
    with pytest.raises(ValueError), ledger(tmp_path):
        pass


def test_stopped_usage_matches_pinned_publication_without_redispatch(tmp_path, monkeypatch):
    plan = freeze([family(0)], manifest=key(88), block_families=1)
    registry = tmp_path / "shared.db"
    init_registry(registry)
    opts = dict(registry=registry, authorize=lambda: True, publication=key(123))
    path = tmp_path / "meter"

    def abort(*args):
        raise RuntimeError("stop after receipt")

    with plan.ledger(path) as b:
        plan.open_native_block(b, 0, **opts)
        monkeypatch.setattr(b, "_finish_return", abort)
        with pytest.raises(RuntimeError, match="stop after receipt"):
            send(b, b.next_ids()[0])
        assert b.status()["returned_unsettled"] == 1
        with pytest.raises(ValueError):
            plan.recover_stopped_usage(path, **opts)
        b.stop_short()
    with pytest.raises(ValueError):
        plan.recover_stopped_usage(path, **dict(opts, publication=key(888)))
    with pytest.raises(FileNotFoundError):
        plan.recover_stopped_usage(path, **dict(opts, registry=tmp_path / "absent"))
    with pytest.raises(PermissionError):
        plan.recover_stopped_usage(path, **dict(opts, authorize=lambda: False))
    assert plan.recover_stopped_usage(path, **opts) == 1
    assert plan.recover_stopped_usage(path, **opts) == 0
    with plan.ledger(path).reconcile_stopped() as b:
        assert b.status()["dispatched"] == b.status()["exposures"] == 1
        assert b.status()["settled_without_receipt"] == 1
        assert b.next_ids() == ()
        b.seal()
    with pytest.raises(ValueError):
        plan.recover_stopped_usage(path, **opts)


def test_prejournal_ledger_uses_legacy_settlement_without_schema_change(tmp_path):
    with ledger(tmp_path) as b:
        b._connection().execute("DROP TABLE ctx_returned")
        b.expose()
        send(b, "a")
        assert b.status()["returned_unsettled"] == 0
        assert b.status()["settled_without_receipt"] == 1
    with ledger(tmp_path) as b:
        assert not b._has_journal(b._connection())
        assert b.recover_metering(registration=b.registration(), authorize=lambda: True) == 0


def test_family_plan_pins_original_requests_and_prevents_cross_version_replay(tmp_path):
    groups = [family(i) for i in range(64)]
    plan = freeze(groups, manifest=key(88), block_families=4)
    assert len(plan.blocks) == 16 and plan.width == 96
    assert all(len({f.domain for f in block}) == 2 for block in plan.blocks)
    registry = tmp_path / "shared.db"
    init_registry(registry)
    opts = dict(registry=registry, authorize=lambda: True, publication=key(123))
    path = tmp_path / "meter"
    with plan.ledger(path) as b:
        with pytest.raises(ValueError):
            b.expose()
        with pytest.raises(PermissionError):
            plan.open_native_block(
                b, 0, registry=registry, authorize=lambda: False, publication=key(123)
            )
        assert b.status()["exposures"] == 0
        plan.open_native_block(b, 0, **opts)
        first = b.next_ids()[0]
        send(b, first)
        b.score(first, passed=True, limited=False)
    with plan.ledger(path) as b:
        with pytest.raises(ValueError):
            charge(b, b.next_ids()[0])
        plan.open_native_block(b, 0, **opts)
        assert b.status()["exposures"] == 1 and len(b.next_ids()) == 95
    for other in (plan, freeze(groups, manifest=key(89), block_families=4)):
        with other.ledger(tmp_path / other.binding) as b, pytest.raises(ValueError):
            other.open_native_block(b, 0, **opts)
    with pytest.raises(ValueError):
        freeze([groups[1], groups[1]], manifest=key(89), block_families=2)
    with pytest.raises(ValueError):
        freeze([replace(groups[0], slots=groups[0].slots[:-1])], manifest=key(89), block_families=1)


@pytest.mark.asyncio
async def test_block_transport_marks_real_ledger_before_first_byte(tmp_path, monkeypatch):
    plan = freeze([family(0)], manifest=key(8), block_families=1)
    registry = tmp_path / "records"
    init_registry(registry)
    host = "ws-synthetic.cn-beijing.maas.aliyuncs.com"
    with pytest.raises(ValueError):
        BlockTransport(host, "mock", tmp_path, plan=plan, ceiling_fen=47)
    async with BlockTransport(host, "mock", tmp_path, plan=plan, ceiling_fen=48) as client:
        client.bind_trial(str(uuid4()), str(uuid4()), f"https://{host}/compatible-mode/v1")
        client.accept_metered_limits()
        client.open_block(0, registry=registry, publication=key(7), authorize=lambda: True)

        async def stream(*args):
            assert client.ledger.status()["dispatched"] == 1
            usage = SimpleNamespace(
                input_tokens=9, output_tokens=2, total_tokens=11, cached_tokens=1
            )
            yield SimpleNamespace(
                message_delta="ok",
                response=SimpleNamespace(
                    content="ok", usage=usage, finish_reason="stop", tool_calls=()
                ),
            )

        monkeypatch.setattr(
            ctx43_gateway,
            "build_gateway",
            lambda *a, **kw: (SimpleNamespace(stream=stream), "offline"),
        )
        request = client.ledger.next_ids()[0]
        msg = [{"role": "user", "content": "local synthetic"}]
        with pytest.raises(PermissionError):
            await client.ask(request, "test", "test")
        with pytest.raises(PermissionError):
            await client.request(request, msg, window=1536, reserve=160)
        assert client.ledger.occupied() == 0
        reply, _ = await client.request(
            request, msg, window=1536, reserve=160, authorize=lambda: True
        )
        assert reply == "ok" and client.ledger.status()["settled_without_receipt"] == 1
