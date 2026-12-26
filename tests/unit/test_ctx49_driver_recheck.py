"""CTX49 only: prepared DEV plans must fail closed before entering a changed trial."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from scripts.ctx43_panel import digest
from tests.unit.test_ctx45_driver import _slot
from tests.unit.test_ctx49_protocol import dev  # noqa: F401

from scripts import ctx49_protocol as protocol


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_unchanged_prepared_trial_dispatches_once(dev, arm):  # noqa: F811
    study, request, receipts = dev
    args = _slot(study, arm)
    plan = asyncio.run(study.prepare(**args))
    result = asyncio.run(plan.execute())
    request.assert_awaited_once()
    assert len(receipts) == 1
    assert receipts[0]["slot"] == args["case_identity"].case_id
    assert receipts[0]["arm"] == arm
    assert result.observation["result_digest"] == digest(receipts[0])


def _drift(study, args, fault):
    row = study.rows[0]
    item = args["item"]
    variant = args["variant"]
    slot = args["case_identity"]
    if fault == "gold-value":
        row["gold"]["values"][0] = "紫"
    elif fault == "gold-and-source":
        row["gold"]["values"][0] = "紫"
        item.source_provenance["source_id"] = digest(row)
    elif fault == "gold-ref":
        row["gold"]["groups"][0][0] = "e2"
    elif fault == "authority":
        row["authority"] = True
    elif fault == "receipt":
        row["receipt"] = "pending"
    elif fault == "case-replacement":
        study.rows[0] = study.rows[1]
    elif fault == "case-source":
        item.source_provenance["source_id"] = digest("different source")
    elif fault == "case-input":
        item.input["state_snapshot"]["object"] = "M18"
    elif fault == "case-id":
        item.id = "other-item"
    elif fault == "variant-id":
        variant.id = "other-variant"
    elif fault == "variant-hash":
        variant.variant_hash = digest("different variant")
    elif fault == "slot-id":
        slot.case_id = "different-slot"
    elif fault == "slot-repetition":
        slot.repetition_index = 1  # Still a valid index, but for a different execution.
    elif fault == "slot-owner":
        slot.owner = "other-owner"
    elif fault == "slot-generation":
        slot.generation += 1
    elif fault == "paired-rebind":
        # Both live fields still agree. Comparing only live foreign keys is insufficient.
        slot.variant_id = variant.id = "new-variant"
    elif fault == "renewed-lease":
        slot.generation = args["run"].lease_generation = 2
    else:
        raise AssertionError("unknown drift fixture")


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
@pytest.mark.parametrize(
    "fault",
    [
        "gold-value",
        "gold-ref",
        "gold-and-source",
        "authority",
        "receipt",
        "case-replacement",
        "case-source",
        "case-input",
        "case-id",
        "variant-id",
        "variant-hash",
        "slot-id",
        "slot-repetition",
        "slot-owner",
        "slot-generation",
        "paired-rebind",
        "renewed-lease",
    ],
)
def test_prepared_binding_drift_blocks_trial(dev, monkeypatch, arm, fault):  # noqa: F811
    study, request, receipts = dev
    args = _slot(study, arm)
    enter = AsyncMock(wraps=protocol.execute)
    monkeypatch.setattr(protocol, "execute", enter)
    plan = asyncio.run(study.prepare(**args))
    _drift(study, args, fault)

    with pytest.raises(ValueError):
        asyncio.run(plan.execute())
    enter.assert_not_awaited()
    request.assert_not_awaited()
    assert study.failed and not receipts
    assert not list(study.directory.glob("*.sqlite"))
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plan.execute())
    request.assert_not_awaited()
