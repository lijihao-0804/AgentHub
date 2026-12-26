"""Public development inputs and fabricated slots only, with an in-memory transport."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from scripts import ctx43_driver as driver
from scripts import ctx43_experiment as native
from scripts import ctx46_protocol as protocol
from scripts.ctx43_panel import digest
from scripts.ctx43_trial import PROMPT, RESERVE
from tests.unit.test_ctx45_driver import _pair, _slot
from tests.unit.test_ctx45_experiment import _dev

FLAG = "ctx46"
TAG = "ctx46-evidence-v1"


def test_release_shapes_and_origin():
    assert len(native._items(_dev(), "DEV", evidence=FLAG)) == 20
    cases = []
    for index in range(11):
        for row in _dev():
            row["family"] += f"-synthetic-{index}"
            row["events"][0]["text"] += f"合成批次{index}。"
            cases.append(row)
    for split, batch in (("DEV", cases), ("HOLDOUT", cases[:200])):
        with pytest.raises(ValueError, match="size"):
            native._items(batch, split, evidence=FLAG)
    rows = native._items(cases, "HOLDOUT", evidence=FLAG)
    assert len(rows) == 220 and len(set(native.order_slots(len(rows)))) == 1320
    assert all(row["source_provenance"]["study"] == TAG for row in rows)
    first = rows[0]["source_provenance"]
    other = next(
        r["source_provenance"]["domain_hash"]
        for r in rows
        if r["source_provenance"]["domain_hash"] != first["domain_hash"]
    )
    for row in rows:
        if row["source_provenance"]["family_id"] == first["family_id"]:
            row["source_provenance"]["domain_hash"] = other
    with pytest.raises(ValueError, match="Unbalanced"):
        native._evidence_pairs(rows, "HOLDOUT", FLAG)


def test_study_round_trip():
    new = NS(variant_metadata={"protocol": TAG})
    old = NS(variant_metadata={"protocol": "ctx45-evidence-v1"})
    assert native._studies([new], None, None) == (False, FLAG)
    for variants, flag in (([new, old], None), ([old], FLAG), ([new], True), ([new], "ctx45")):
        with pytest.raises(ValueError):
            native._studies(variants, None, flag)
    with pytest.raises(ValueError):
        native._selection(True, FLAG)


def _build(tmp_path, request, receipts, contracts):
    return driver.StudyDriver(
        cases=_pair(),
        contracts=contracts,
        method_hash="a" * 64,
        transport=NS(request=request),
        directory=tmp_path / "world",
        write_receipt=receipts.append,
        evidence=FLAG,
    )


@pytest.mark.parametrize("arm,strategy", [("baseline", "linked"), ("candidate", "resolved")])
def test_actual_system_and_single_answer(tmp_path, arm, strategy):
    prompts = {"baseline": PROMPT, "candidate": protocol.CANDIDATE_PROMPT}
    assert native._assignment(arm, evidence=FLAG) == {"1536": strategy}
    native._evidence_prompt(NS(system_prompt=prompts[arm]), arm, FLAG)
    with pytest.raises(ValueError, match="prompt"):
        native._evidence_prompt(
            NS(system_prompt=prompts[arm]), next(k for k in prompts if k != arm), FLAG
        )
    request = AsyncMock(return_value=("{}", dict(input_tokens=20, output_tokens=1, elapsed_ms=1)))
    receipts = []
    d = _build(tmp_path, request, receipts, asyncio.run(protocol.preflight(_pair())))
    args = _slot(d, arm)
    assert args["variant"].variant_metadata["protocol"] == TAG
    plan = asyncio.run(d.prepare(**args))
    result = asyncio.run(plan.execute())
    assert result.observation["driver_version"] == "ctx46-1"
    assert request.await_args.args[1][0] == {"role": "system", "content": prompts[arm]}
    assert request.await_args.kwargs == {"window": 1536, "reserve": RESERVE}
    assert len(receipts) == 1 and receipts[0]["arm"] == arm
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plan.execute())
    request.assert_awaited_once()


@pytest.mark.parametrize(
    "field", ["version", "arms", "prompt", "candidate_prompt", "families_per_domain"]
)
def test_method_drift(tmp_path, monkeypatch, field):
    contracts = asyncio.run(protocol.preflight(_pair()))
    monkeypatch.setitem(protocol.METHOD, field, "drift")
    with pytest.raises(ValueError, match="ctx46 method"):
        _build(tmp_path, AsyncMock(), [], contracts)


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_wrong_system_even_with_matching_wire(tmp_path, monkeypatch, arm):
    other = protocol.CANDIDATE_PROMPT if arm == "baseline" else PROMPT
    messages = [{"role": "system", "content": other}, {"role": "user", "content": "合成"}]
    contracts = asyncio.run(protocol.preflight(_pair()))
    contracts[int(arm == "candidate")]["wire"] = digest(messages)
    request = AsyncMock()
    d = _build(tmp_path, request, [], contracts)

    async def wrong(row, layout, *, arm, scope, path, transport):
        await transport.request(scope.ref("call:answer"), messages, window=1536, reserve=RESERVE)

    monkeypatch.setattr(protocol, "execute", wrong)
    plan = asyncio.run(d.prepare(**_slot(d, arm)))
    with pytest.raises(ValueError, match="unbound ctx46 answer"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()


@pytest.mark.parametrize("field", ["prompt", "wire", "policy"])
def test_changed_after_prepare(tmp_path, monkeypatch, field):
    request = AsyncMock()
    d = _build(tmp_path, request, [], asyncio.run(protocol.preflight(_pair())))
    plan = asyncio.run(d.prepare(**_slot(d, "candidate")))
    if field == "prompt":
        changed = protocol.CANDIDATE_PROMPT + "!"
        monkeypatch.setattr(protocol, "CANDIDATE_PROMPT", changed)
        monkeypatch.setitem(protocol.METHOD, "candidate_prompt", digest(changed))
    elif field == "wire":
        d.contracts[1]["wire"] = digest("changed")
    else:
        monkeypatch.setitem(protocol.METHOD, "policy", "changed")
    with pytest.raises(ValueError, match="unbound ctx46"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
