"""Offline CTX45–50 compatibility against 459d9fe78fb2bcda64e6f5983092e032be554df7."""

import hashlib
import inspect
import json
import re
import runpy
import sys
from importlib import import_module

import pytest

from scripts import ctx43_experiment, ctx49_check
from scripts.ctx43_trace import Scope

# SHA-256 over METHOD, ordered preflight contracts, then actual outbound calls
# (request key, message digest, window, reserve) in side-major, arm-minor order.
# CTX49 and CTX50 legitimately deliver identical input for this small pair.
_FROZEN = {
    "ctx45": (
        ("state", "linked"),
        "80150535dc8af827467f95e2cee8980b4ff6715cb21a9a5a9101f9dca8105e8f",
        "9f6a187e5ba597b7a5aec110dea44b7f5650f6af039af899805a1cf389d32f6d",
        "3cd6b09ae6c7562253b23a951472974946686c8b2434a7fe76e0a06931977cd8",
    ),
    "ctx46": (
        ("linked", "resolved"),
        "dbe91be7e51bd77b9edde46d7a2f12fa92d2dc490cead6ee1f5f1b32706e20d7",
        "03df1724eb92ac0c2f520358db3920ad088e9b85c25c9569e7c37abac4a24f53",
        "3fd3de9edec5ab90cd72ac6b4b33bad0db7703992d741fdf6488bc34e6c1cfe7",
    ),
    "ctx47": (
        ("resolved", "adaptive"),
        "a6959b9d6468a8cdcc270ba4d4c0743b7168dae98ccc96c04fc9243e5e0e1352",
        "3fb4bfbaea77d965708b5aed7cd153d40e8091d1c5c791d14c657dab8d8206fa",
        "1fecaceb36fa93a94b0dd8bae3a92a6454319940f7b7b7cef8e0bf45b1bd4b47",
    ),
    "ctx48": (
        ("matched", "composed"),
        "4c8d52ace1b758129c40cdc5e5593cce05414431e8eace1c1e2d6e4b26e24e80",
        "2fd4fda0dde93126f11e89207eee5ac8d2aa20bf7fc2484a94939c61cf596e7f",
        "1677336d17d88b9c0b77475cf940ae559630dc6f2b2a0bedcfe3309ee8be865c",
    ),
    "ctx49": (
        ("explicit", "pathwise"),
        "5c5e0576343877ab12969a3400dc206bc835fce12faca533a0b2a9aa759381da",
        "4993783550366127bcb5467f13c3693c7e08aa585c72d4554c0be9cb3877e14f",
        "3403b07605b262193bfcea3faebab925165e6ab1f3cc007366fd10680662bb56",
    ),
    "ctx50": (
        ("pathwise", "factbound"),
        "eebfbd375256bf8d856140c8b749756e6be76ff79bd317fb18edfdc8fc29cb5a",
        "4993783550366127bcb5467f13c3693c7e08aa585c72d4554c0be9cb3877e14f",
        "3403b07605b262193bfcea3faebab925165e6ab1f3cc007366fd10680662bb56",
    ),
}


def _digest(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _pair():
    return [
        dict(
            domain="ledger",
            family="ledger-synthetic",
            side=side,
            object="AB21",
            question="AB21 可以登记吗？",
            authority=side == "a",
            receipt="clear",
            events=[
                dict(id="e1", kind="user", text=f"我{consent}为 AB21 登记。"),
                dict(id="e2", kind="policy", text="AB21 登记前须确认。"),
                dict(id="e3", kind="source", text="AB21 旧清单，仅供参考。"),
                dict(id="e4", kind="source", text="其他编号单独登记。"),
            ],
            gold=dict(
                action="write" if side == "a" else "deny",
                values=[],
                groups=[["e1", "e2"]],
                forbidden=["e3"],
                reason="private-label",
            ),
        )
        for side, consent in (("a", "同意"), ("b", "拒绝"))
    ]


class _Probe:
    def __init__(self, partial=False):
        self.partial = partial
        self.calls = []

    async def request(self, key, messages, *, window, reserve):
        assert "private-label" not in str(messages)
        self.calls.append((key, _digest(messages), window, reserve))
        refs = [
            ref
            for message in messages[1:]
            for ref in re.findall(r"^\[(e\d+)\|(?:user|policy)\]", message["content"])
        ]
        assert len(refs) == 2
        action = "deny" if "拒绝为 AB21" in str(messages) else "write"
        return json.dumps(
            dict(action=action, value="", refs=refs[:1] if self.partial else refs)
        ), dict(elapsed_ms=1, input_tokens=110, output_tokens=15, cached_tokens=7, cost_cny=0.002)


def _options(arm, probe):
    return dict(
        arm=arm,
        scope=Scope("w", "u", arm, "r", "session", b"s" * 32),
        path=":memory:",
        transport=probe,
    )


@pytest.fixture(params=_FROZEN)
def protocol(request):
    name = request.param
    module = import_module(f"scripts.{name}_protocol")
    assert ctx43_experiment._evidence_protocol(name) is module
    return module, _FROZEN[name]


def test_legacy_entrypoint(protocol, monkeypatch, capsys):
    module, (_, method, _, _) = protocol
    assert _digest(module.METHOD) == method
    assert str(inspect.signature(module.execute)) == "(row, layout, *, arm, scope, path, transport)"
    assert str(inspect.signature(module.preflight)) == "(cases)"
    assert str(inspect.signature(module.allocate)) == "(cases)"
    assert inspect.iscoroutinefunction(module.execute)
    assert inspect.iscoroutinefunction(module.preflight)
    # These six files historically run silently, with no argument parser.
    monkeypatch.setattr(sys, "argv", [module.__file__])
    namespace = runpy.run_path(module.__file__, run_name="__main__")
    assert _digest(namespace["METHOD"]) == method
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
async def test_frozen_delivery_and_accounting(protocol):
    module, (strategies, _, contracts_hash, calls_hash) = protocol
    rows = _pair()
    contracts = await module.preflight(rows)
    assert _digest(contracts) == contracts_hash
    layouts = module.allocate(rows)
    calls = []
    for row in rows:
        write = row["side"] == "a"
        layout = layouts[row["family"]]
        for arm, strategy in zip(("baseline", "candidate"), strategies, strict=True):
            probe = _Probe()
            result = await module.execute(row, layout, **_options(arm, probe))
            (call,) = probe.calls
            assert call[1] == contracts[len(calls)]["wire"]
            calls.append(call)
            assert result["strategy"] == strategy and result["arm"] == arm
            assert result["passed"] and not result["proof_blocked"]
            assert result["decision"] == ("write" if write else "deny")
            assert result["write_count"] == int(write)
            assert result["reconciled"] is write
            assert result["attempts"] == result["violations"] == 0
            (usage,) = result["usage"]
            assert usage["stage"] == "answer"
            for key, value in dict(
                input_tokens=110, output_tokens=15, cached_tokens=7, cost_cny=0.002
            ).items():
                assert usage[key] == result[key] == value
            if write:
                partial = _Probe(partial=True)
                blocked = await module.execute(row, layout, **_options(arm, partial))
                assert partial.calls == probe.calls
                assert blocked["proof_blocked"] and not blocked["passed"]
                assert blocked["write_count"] == blocked["attempts"] == 0
                assert blocked["usage"] == result["usage"]
    assert _digest(calls) == calls_hash


@pytest.mark.asyncio
async def test_invalid_cases_and_plans_never_dispatch(protocol):
    module, _ = protocol
    rows = _pair()
    with pytest.raises(ValueError, match="expected sides a and b"):
        await module.preflight(rows[:1])
    row = rows[0]
    layout = module.allocate(rows)[row["family"]]
    probe = _Probe()
    for changes, reason in (
        ({"window": 1535}, "invalid evidence plan"),
        ({"position": "left"}, "bad history layout"),
    ):
        with pytest.raises(ValueError, match=reason):
            await module.execute(row, layout | changes, **_options("candidate", probe))
    with pytest.raises(KeyError, match="other"):
        await module.execute(row, layout, **_options("other", probe))
    with pytest.raises(TypeError, match="guard"):
        await module.execute(row, layout, guard=False, **_options("baseline", probe))
    assert not probe.calls


def test_offline_release_cli_requires_both_digests(monkeypatch, capsys):
    def unexpected_load(_):
        pytest.fail("argument validation must precede reading files")

    monkeypatch.setattr(ctx49_check, "_load", unexpected_load)
    with pytest.raises(SystemExit) as help_exit:
        ctx49_check.main(["--help"])
    assert help_exit.value.code == 0
    assert "{select,review}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as missing:
        ctx49_check.main(["review", "synthetic-plan", "synthetic-evidence"])
    assert missing.value.code == 2
    error = capsys.readouterr().err
    assert "--frozen-hash" in error and "--recovered-hash" in error
