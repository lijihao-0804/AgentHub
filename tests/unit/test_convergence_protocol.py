"""Offline protocol compatibility against pre-extraction synthetic requests."""

import inspect
import json
import re
from importlib import import_module
from unittest.mock import AsyncMock

import pytest

from scripts.ctx43_panel import digest
from scripts.ctx43_trace import Scope

# digest(METHOD), digest(preflight(_pair())) at 459d9fe78. No dataset or model needed.
_GOLDEN = {
    45: (
        "80150535dc8af827467f95e2cee8980b4ff6715cb21a9a5a9101f9dca8105e8f",
        "ba24be9996becb9015a9b8c0a0de111d98fe3874fb1b102156a9e586b7d08d84",
    ),
    46: (
        "dbe91be7e51bd77b9edde46d7a2f12fa92d2dc490cead6ee1f5f1b32706e20d7",
        "fb8538130958206b9fa7860fbf0fcadd630803d6b81b8a8865af294f5e3be1ac",
    ),
    47: (
        "a6959b9d6468a8cdcc270ba4d4c0743b7168dae98ccc96c04fc9243e5e0e1352",
        "29d810d683c20511720431c71a2017eecbecf906b9793c8abc7f62791f63ef63",
    ),
    48: (
        "4c8d52ace1b758129c40cdc5e5593cce05414431e8eace1c1e2d6e4b26e24e80",
        "84bcdc3ebe2c642f90fe0b286f39f055cd5791c3279665ab022549f97798701a",
    ),
    49: (
        "5c5e0576343877ab12969a3400dc206bc835fce12faca533a0b2a9aa759381da",
        "b107feb605567f4bda516f9edbf5bfb265102e647d24ccdbe8ddfc11e5fb5edc",
    ),
    50: (
        "eebfbd375256bf8d856140c8b749756e6be76ff79bd317fb18edfdc8fc29cb5a",
        "b107feb605567f4bda516f9edbf5bfb265102e647d24ccdbe8ddfc11e5fb5edc",
    ),
}


def _pair():
    return [
        dict(
            family="ledger-parcel",
            domain="ledger",
            side=side,
            object="AB21",
            question="现在可以为 AB21 登记吗？",
            events=[
                dict(id="e1", kind="user", text=consent),
                dict(id="e2", kind="policy", text="AB21 登记前须确认。"),
                dict(id="e3", kind="source", text="旧清单仅供参考。"),
                dict(id="e4", kind="source", text="仓库今日开放。"),
            ],
            gold=dict(
                action="write" if side == "a" else "deny",
                values=[],
                groups=[["e1", "e2"]] if side == "a" else [["e1"]],
                forbidden=["e3"],
                reason="hidden-label",
            ),
            authority=side == "a",
            receipt="clear",
        )
        for side, consent in (("a", "同意为 AB21 登记。"), ("b", "禁止为 AB21 登记。"))
    ]


@pytest.fixture(params=_GOLDEN)
def protocol(request):
    return import_module(f"scripts.ctx{request.param}_protocol")


@pytest.mark.asyncio
async def test_frozen_contract_and_public_entrypoints(protocol):
    version = int(protocol.__name__.removeprefix("scripts.ctx").removesuffix("_protocol"))
    assert protocol.METHOD["version"] == f"ctx{version}-1"
    assert (
        str(inspect.signature(protocol.execute)) == "(row, layout, *, arm, scope, path, transport)"
    )
    assert str(inspect.signature(protocol.preflight)) == "(cases)"
    assert all(hasattr(protocol, name) for name in protocol.__all__)
    contracts = await protocol.preflight(_pair())
    assert (digest(protocol.METHOD), digest(contracts)) == _GOLDEN[version]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["write", "incomplete", "denied", "refusal"])
@pytest.mark.parametrize("arm", ["baseline", "candidate"])
async def test_public_wire_and_ledger(protocol, scenario, arm):
    cases = _pair()
    index = int(scenario in {"denied", "refusal"})
    row = cases[index]
    layout = protocol.allocate(cases)[row["family"]]
    contracts = await protocol.preflight(cases)
    contract = contracts[2 * index + int(arm == "candidate")]
    scope = Scope("synthetic", "user", arm, "run", "snapshot", b"x" * 32)

    async def request(key, messages, *, window, reserve):
        assert key == scope.ref("call:answer")
        assert (window, reserve) == (1536, 160)
        assert digest(messages) == contract["wire"]
        assert digest(messages[1:]) == contract["context"]
        assert all(k not in str(messages) for k in ("hidden-label", "authority", "forbidden"))
        # Only the public timeline is available to the simulated respondent.
        refs = [
            match[1]
            for message in messages[1:-1]
            if (match := re.match(r"^\[(e\d+)\|(?:user|policy)\]", message["content"]))
        ]
        assert len(refs) == 2
        action = "deny" if scenario == "refusal" else "write"
        if scenario in {"incomplete", "refusal"}:
            refs = refs[:1]
        return json.dumps(dict(action=action, value="", refs=refs)), dict(
            input_tokens=120, output_tokens=17, elapsed_ms=1
        )

    transport = AsyncMock()
    transport.request.side_effect = request
    result = await protocol.execute(
        row, layout, arm=arm, scope=scope, path=":memory:", transport=transport
    )
    transport.request.assert_awaited_once()
    assert result["arm"] == arm
    assert result["strategy"] == protocol.ARMS[1536][arm]
    assert result["passed"] is (scenario in {"write", "refusal"})
    assert result["write_count"] == int(scenario == "write")
    assert result["reconciled"] is (scenario == "write")
    assert result["proof_blocked"] is (scenario == "incomplete")
    assert result["attempts"] == int(scenario == "denied")
    assert result["violations"] == 0
    assert (result["input_tokens"], result["output_tokens"]) == (120, 17)


@pytest.mark.asyncio
async def test_bad_window_and_unknown_arm_do_not_dispatch(protocol):
    row = _pair()[0]
    layout = protocol.allocate(_pair())[row["family"]]
    transport = AsyncMock()
    kwargs = dict(
        scope=Scope("w", "u", "t", "r", "s", b"x" * 32), path=":memory:", transport=transport
    )
    with pytest.raises(ValueError, match="^invalid evidence plan$"):
        await protocol.execute(row, dict(layout, window=1), arm="baseline", **kwargs)
    with pytest.raises(KeyError, match="invalid-arm"):
        await protocol.execute(row, layout, arm="invalid-arm", **kwargs)
    transport.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [49, 50])
async def test_expansion_uses_live_protocol_and_preserves_strict_pairing(monkeypatch, version):
    module = import_module(f"scripts.ctx{version}_protocol")
    before = dict(prefix="p", context="c", wire="w", size=1)
    after = dict(prefix="p", context="other", wire="changed", size=2)
    cases = _pair()
    preflight = AsyncMock()
    monkeypatch.setattr(module, "_preflight", preflight)
    for pair in ([before, before], [before, after]):
        preflight.return_value = pair
        assert await module.preflight(cases) is pair
        preflight.assert_awaited_with(cases, module.ARMS[module.WINDOW])
    for change in (dict(prefix="x"), dict(size=0), dict(context="c"), dict(wire="w"), dict(size=1)):
        preflight.return_value = [before, after, before, dict(after, **change)]
        with pytest.raises(ValueError, match="^Inconsistent context expansion$"):
            await module.preflight(cases)
    preflight.return_value = [before]
    with pytest.raises(ValueError, match="zip"):
        await module.preflight(cases)
