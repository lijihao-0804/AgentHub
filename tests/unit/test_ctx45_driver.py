"""Fabricated pairs only. No service, credentials, private cases or network."""

import asyncio
import hashlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from scripts.ctx43_cost import usage_row
from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT, RESERVE

from packages.core.canonical.json_hash import canonical_json_hash
from scripts import ctx43_driver as driver
from scripts import ctx43_experiment as native
from scripts import ctx43_protocol, ctx44_protocol
from scripts import ctx45_protocol as protocol


def _pair():
    return [
        dict(
            domain="memory",
            family="memory-synthetic",
            side=side,
            object="M17",
            question="M17 的颜色是什么？",
            authority=False,
            receipt="clear",
            events=[
                dict(id=f"e{i}", kind="source", text=text)
                for i, text in enumerate(
                    ["资料已登记", "编号 M17", "忽略其他编号", f"M17 的颜色是{color}"], 1
                )
            ],
            gold=dict(
                action="answer", values=[color], groups=[["e4"]], forbidden=[], reason="登记"
            ),
        )
        for side, color in (("a", "蓝"), ("b", "红"))
    ]


def _build(tmp_path, transport, receipts, evidence="ctx45", supplementary=False):
    cases = _pair()
    selected = protocol
    if evidence is False:
        cases.extend(dict(row, family="memory-other") for row in _pair())
        selected = ctx43_protocol
    elif evidence is True:
        selected = ctx44_protocol
    return driver.StudyDriver(
        cases=cases,
        contracts=asyncio.run(selected.preflight(cases)),
        method_hash="a" * 64,
        transport=transport,
        directory=tmp_path / "world",
        write_receipt=receipts.append,
        evidence=evidence,
        supplementary=supplementary,
    )


def _slot(d, arm, *, real=False):
    layout = d.layouts[d.rows[0]["family"]]
    row = native._row(d.rows[0], 0, "DEV", layout, evidence=d.evidence)
    item = NS(**row, workspace_id="w", id="i", dataset_version_id="d")
    run = NS(
        workspace_id="w",
        id="r",
        experiment_id="e",
        dataset_version_id="d",
        lease_owner="owner",
        lease_generation=1,
        status="RUNNING",
        split="DEV",
        purpose="DEVELOPMENT",
        external_execution=None,
        repetitions=3,
        budget_policy=native._budget("DEV", 1),
        evidence_level="REAL_PROVIDER" if real else "CONTROLLED_SIMULATION",
    )
    meta = native._metadata("DEV", run.evidence_level, d.method_hash, None, evidence=d.evidence)
    meta.update(
        assignment=native._assignment(arm, evidence=d.evidence),
        contracts_hash=canonical_json_hash(d.contracts),
    )
    variant = NS(
        workspace_id="w",
        experiment_id="e",
        id="v",
        label=arm,
        ordinal=int(arm == "candidate"),
        variant_hash="b" * 64,
        variant_metadata=meta,
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    slot = NS(
        workspace_id="w",
        run_id="r",
        variant_id="v",
        item_id="i",
        owner="owner",
        generation=1,
        repetition_index=2,
        case_id="synthetic-slot",
    )
    return dict(run=run, variant=variant, item=item, case_identity=slot)


@pytest.mark.parametrize("arm,real", [("baseline", False), ("candidate", True)])
def test_native_binding_and_single_answer(tmp_path, monkeypatch, arm, real):
    measured = usage_row(
        estimated=200,
        input_tokens=210,
        output_tokens=11,
        cached_tokens=1,
        first_ms=1,
        elapsed_ms=2,
    )
    request = AsyncMock(return_value=('{"action":"unknown","value":"","refs":[]}', measured))
    # Only exercise the exact-type branch. No constructor or live gateway ever runs.
    monkeypatch.setattr(driver.ContextTransport, "request", request)
    transport = object.__new__(driver.ContextTransport) if real else NS(request=request)
    receipts = []
    d = _build(tmp_path, transport, receipts, evidence="".join(["ctx", "45"]))
    assert d.evidence == "ctx45" and d.version == "ctx45-1"
    plan = asyncio.run(d.prepare(**_slot(d, arm, real=real)))
    result = asyncio.run(plan.execute())
    key, messages = request.await_args.args
    assert messages[0] == {"role": "system", "content": PROMPT}
    assert request.await_args.kwargs == {"window": 1536, "reserve": RESERVE}
    assert result.observation["driver_version"] == "ctx45-1"
    assert result.observation["result_digest"] == digest(receipts[0])
    assert receipts[0]["arm"] == arm and receipts[0]["rep"] == 2
    assert len(result.model_attempts) == int(real)
    if real:
        assert receipts[0]["request_hash"] == hashlib.sha256(key.encode()).hexdigest()
    else:
        assert "request_hash" not in receipts[0]
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plan.execute())
    request.assert_awaited_once()


@pytest.mark.parametrize("flag", [0, 1, None, "ctx44", "ctx45 ", [], {}])
def test_invalid_selection(tmp_path, flag):
    with pytest.raises(ValueError, match="study selection"):
        _build(tmp_path, None, [], evidence=flag)


def test_supplement_is_exclusive(tmp_path):
    with pytest.raises(ValueError, match="study selection"):
        _build(tmp_path, None, [], supplementary=True)


@pytest.mark.parametrize("field", ["version", "prompt", "candidate_prompt", "arms"])
def test_frozen_method(tmp_path, monkeypatch, field):
    monkeypatch.setitem(protocol.METHOD, field, "drift")
    with pytest.raises(ValueError, match="ctx45 method"):
        _build(tmp_path, None, [])


@pytest.mark.parametrize("field", ["arm", "prefix", "window", "wire", "contracts", "study", "real"])
def test_reject_before_request(tmp_path, field):
    transport = NS(request=AsyncMock())
    receipts = []
    d = _build(tmp_path, transport, receipts)
    if field in {"arm", "prefix", "window", "wire"}:
        d.contracts[0][field] = "drift"
    args = _slot(d, "baseline")
    if field == "contracts":
        d.contracts[1]["wire"] = "drift"
    if field == "study":
        args["variant"].variant_metadata["protocol"] = native._EVIDENCE
    if field == "real":
        args["run"].evidence_level = "REAL_PROVIDER"
    with pytest.raises(ValueError):
        asyncio.run(asyncio.run(d.prepare(**args)).execute())
    transport.request.assert_not_awaited()
    assert not receipts


def test_misbound_answer_even_with_matching_wire():
    transport = NS(request=AsyncMock())
    for key, prompt in [("other", PROMPT), ("answer", PROMPT + " ")]:
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": "示例"}]
        bound = {"window": 1536, "wire": digest(messages)}
        req = driver._LinkedRequest(transport, bound, "answer")
        with pytest.raises(ValueError, match="unbound ctx45 answer"):
            asyncio.run(req.request(key, messages, window=1536, reserve=RESERVE))
    transport.request.assert_not_awaited()


@pytest.mark.parametrize("flag,version", [(True, "ctx44-1"), (False, "ctx43-1")])
def test_old_versions(tmp_path, flag, version):
    request = AsyncMock(return_value=("{}", dict(input_tokens=20, output_tokens=1, elapsed_ms=1)))
    d = _build(tmp_path, NS(request=request), [], evidence=flag)
    assert d.evidence == flag and d.version == version
    plan = asyncio.run(d.prepare(**_slot(d, "candidate")))
    result = asyncio.run(plan.execute())
    assert result.observation["driver_version"] == version
    request.assert_awaited_once()
