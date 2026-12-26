"""Native ctx47 DEV dispatch using fabricated records and an in-memory answer."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from scripts import ctx43_driver as driver
from scripts import ctx46_protocol as previous
from scripts import ctx47_protocol as protocol
from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT, RESERVE
from tests.unit.test_ctx45_driver import _pair, _slot


def _build(tmp_path, contracts, evidence="ctx47", factory=SimpleNamespace):
    request = AsyncMock(return_value=("{}", dict(input_tokens=20, output_tokens=1, elapsed_ms=1)))
    receipts = []
    study = driver.StudyDriver(
        cases=_pair(),
        contracts=contracts,
        method_hash="a" * 64,
        transport=factory(request=request),
        directory=tmp_path / "world",
        write_receipt=receipts.append,
        evidence=evidence,
    )
    return study, request, receipts


@pytest.fixture
def contracts():
    return asyncio.run(protocol.preflight(_pair()))


@pytest.mark.parametrize("arm,strategy", [("baseline", "resolved"), ("candidate", "adaptive")])
def test_shared_prompt_distinct_dispatch(tmp_path, contracts, arm, strategy):
    study, request, receipts = _build(tmp_path, contracts)
    args = _slot(study, arm)
    assert args["variant"].variant_metadata["assignment"] == {"1536": strategy}
    assert study.prompts == dict.fromkeys(("baseline", "candidate"), previous.CANDIDATE_PROMPT)
    plan = asyncio.run(study.prepare(**args))
    result = asyncio.run(plan.execute())
    assert result.observation["driver_version"] == "ctx47-1"
    assert len(receipts) == 1
    assert (receipts[0]["arm"], receipts[0]["strategy"]) == (arm, strategy)
    assert receipts[0]["rep"] == 2
    messages = request.await_args.args[1]
    assert messages[0] == {"role": "system", "content": previous.CANDIDATE_PROMPT}
    assert digest(messages) == contracts[int(arm == "candidate")]["wire"]
    assert request.await_args.kwargs == {"window": 1536, "reserve": RESERVE}
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plan.execute())
    request.assert_awaited_once()


@pytest.mark.parametrize(
    "field", ["version", "arms", "prompt", "candidate_prompt", "families_per_domain"]
)
def test_invalid_method(tmp_path, contracts, monkeypatch, field):
    monkeypatch.setitem(protocol.METHOD, field, "changed")
    with pytest.raises(ValueError, match="ctx47"):
        _build(tmp_path, contracts)


def test_both_prompts_must_still_match_previous_candidate(tmp_path, contracts, monkeypatch):
    for field in ("PROMPT", "CANDIDATE_PROMPT"):
        monkeypatch.setattr(protocol, field, PROMPT)
        monkeypatch.setitem(protocol.METHOD, field.lower(), digest(PROMPT))
    with pytest.raises(ValueError, match="prompt"):
        _build(tmp_path, contracts)


@pytest.mark.parametrize("field", ["window", "prefix", "arm", "contracts_hash"])
def test_invalid_binding_before_prepare(tmp_path, contracts, field):
    if field != "contracts_hash":
        contracts[1][field] = {"window": 4096, "prefix": "changed", "arm": "baseline"}[field]
    study, request, receipts = _build(tmp_path, contracts)
    args = _slot(study, "candidate")
    if field == "contracts_hash":
        args["variant"].variant_metadata[field] = "0" * 64
    with pytest.raises(ValueError):
        asyncio.run(study.prepare(**args))
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("change", ["wire", "replace", "layout", "method", "prompt"])
def test_drift_after_prepare(tmp_path, contracts, monkeypatch, change):
    study, request, receipts = _build(tmp_path, contracts)
    plan = asyncio.run(study.prepare(**_slot(study, "baseline")))
    if change == "wire":
        study.contracts[0]["wire"] = digest("drift")
    elif change == "replace":
        study.contracts[0] = dict(study.contracts[0], wire=digest("drift"))
    elif change == "layout":
        study.layouts[study.rows[0]["family"]]["seed"] += 1
    elif change == "method":
        monkeypatch.setitem(protocol.METHOD, "policy", "drift")
    else:
        study.prompts["baseline"] = PROMPT
    with pytest.raises(ValueError, match="ctx47"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
    assert not receipts and study.failed


@pytest.mark.parametrize("change", ["prompt", "key", "role", "no_call"])
def test_wrong_answer_even_with_matching_wire(tmp_path, contracts, monkeypatch, change):
    messages = [
        {"role": "system", "content": PROMPT if change == "prompt" else protocol.PROMPT},
        {"role": "system" if change == "role" else "user", "content": "合成"},
    ]
    contracts[1]["wire"] = digest(messages)
    study, request, receipts = _build(tmp_path, contracts)

    async def wrong(row, layout, *, arm, scope, path, transport):
        if change == "no_call":
            return {"usage": [{"stage": "answer"}]}
        key = scope.ref("call:other" if change == "key" else "call:answer")
        await transport.request(key, messages, window=1536, reserve=RESERVE)

    monkeypatch.setattr(protocol, "execute", wrong)
    plan = asyncio.run(study.prepare(**_slot(study, "candidate")))
    with pytest.raises(ValueError, match="ctx47 answer"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_previous_dev_dispatch_retains_distinct_prompts(tmp_path, arm):
    contracts = asyncio.run(previous.preflight(_pair()))
    study, request, receipts = _build(tmp_path, contracts, evidence="ctx46")
    plan = asyncio.run(study.prepare(**_slot(study, arm)))
    result = asyncio.run(plan.execute())
    assert result.observation["driver_version"] == "ctx46-1"
    expected = PROMPT if arm == "baseline" else previous.CANDIDATE_PROMPT
    assert request.await_args.args[1][0] == {"role": "system", "content": expected}
    assert receipts[0]["strategy"] == previous.ARMS[1536][arm]
    request.assert_awaited_once()


class _BoundStub:
    def __init__(self, *, request):
        self.request = request
        self.verify_trial = Mock(return_value=True)


def _provider_slot(tmp_path, contracts, monkeypatch, *, dev=False, factory=_BoundStub):
    # Only the driver sees a fabricated formal split. No dataset or client is opened.
    if factory is _BoundStub:
        monkeypatch.setattr(driver, "ContextTransport", _BoundStub)
    study, request, receipts = _build(tmp_path, contracts, factory=factory)
    args = _slot(study, "candidate")
    args["run"].evidence_level = "REAL_PROVIDER"
    if not dev:
        args["run"].split = "HOLDOUT"
    layout = study.layouts[study.rows[0]["family"]]
    monkeypatch.setattr(
        driver, "trial_kwargs", Mock(return_value=dict(layout, strategy="adaptive"))
    )
    return study, args, request, receipts


def test_no_real_dev(tmp_path, contracts, monkeypatch):
    study, args, request, receipts = _provider_slot(tmp_path, contracts, monkeypatch, dev=True)
    with pytest.raises(ValueError, match="ctx47 provider"):
        asyncio.run(study.prepare(**args))
    study.transport.verify_trial.assert_not_called()
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("stage", ["prepare", "go"])
@pytest.mark.parametrize("bad", [False, None, 1])
def test_binding_requires_explicit_true(tmp_path, contracts, monkeypatch, stage, bad):
    study, args, request, receipts = _provider_slot(tmp_path, contracts, monkeypatch)
    verify = study.transport.verify_trial
    if stage == "go":
        plan = asyncio.run(study.prepare(**args))
    verify.return_value = bad
    with pytest.raises(ValueError, match="ctx47 provider"):
        asyncio.run(plan.execute() if stage == "go" else study.prepare(**args))
    assert verify.call_args_list == [call("w")] * (2 if stage == "go" else 1)
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("stage", ["prepare", "go"])
def test_even_another_bound_instance_is_rejected(tmp_path, contracts, monkeypatch, stage):
    study, args, request, receipts = _provider_slot(tmp_path, contracts, monkeypatch)
    if stage == "go":
        plan = asyncio.run(study.prepare(**args))
    study.transport = _BoundStub(request=AsyncMock())
    with pytest.raises(ValueError, match="ctx47 transport"):
        asyncio.run(plan.execute() if stage == "go" else study.prepare(**args))
    request.assert_not_awaited()
    study.transport.request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize(
    "field,value",
    [("workspace_id", "other"), ("split", "DEV"), ("evidence_level", "CONTROLLED_SIMULATION")],
)
def test_provider_run_must_stay_bound(tmp_path, contracts, monkeypatch, field, value):
    study, args, request, receipts = _provider_slot(tmp_path, contracts, monkeypatch)
    plan = asyncio.run(study.prepare(**args))
    setattr(args["run"], field, value)
    with pytest.raises(ValueError, match="ctx47"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
    assert not receipts


def test_dev_stub_never_needs_provider_binding(tmp_path, contracts):
    study, request, _ = _build(tmp_path, contracts, factory=_BoundStub)
    plan = asyncio.run(study.prepare(**_slot(study, "baseline")))
    asyncio.run(plan.execute())
    study.transport.verify_trial.assert_not_called()
    request.assert_awaited_once()


def test_verified_instance_reaches_dispatch(tmp_path, contracts, monkeypatch):
    study, args, request, receipts = _provider_slot(tmp_path, contracts, monkeypatch)

    async def stop_at_dispatch(*args, transport, **kwargs):
        assert transport.transport is study.transport
        assert study.transport.verify_trial.call_args_list == [call("w"), call("w")]
        raise RuntimeError("synthetic stop")

    monkeypatch.setattr(protocol, "execute", stop_at_dispatch)
    plan = asyncio.run(study.prepare(**args))
    with pytest.raises(RuntimeError, match="synthetic stop"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("stage", ["prepare", "go"])
@pytest.mark.parametrize("field", ["_workspace", "_organization", "_base"])
def test_gateway_binding_drift(tmp_path, contracts, monkeypatch, stage, field):
    workspace = "00000000-0000-4000-8000-000000000001"
    organization = "00000000-0000-4000-8000-000000000002"

    def fabricated_gateway(*, request):
        # Exercise the real binding code without constructing a client or loading credentials.
        transport = object.__new__(driver.ContextTransport)
        transport._base = "https://first.invalid"
        transport.bind_trial(workspace, organization, transport._base)
        monkeypatch.setattr(driver.ContextTransport, "request", request)
        return transport

    study, args, request, receipts = _provider_slot(
        tmp_path, contracts, monkeypatch, factory=fabricated_gateway
    )
    args["run"].workspace_id = workspace
    if stage == "go":
        plan = asyncio.run(study.prepare(**args))
    other = "https://other.invalid" if field == "_base" else "00000000-0000-4000-8000-000000000003"
    setattr(study.transport, field, other)
    with pytest.raises(PermissionError):
        asyncio.run(plan.execute() if stage == "go" else study.prepare(**args))
    request.assert_not_awaited()
    assert not receipts
