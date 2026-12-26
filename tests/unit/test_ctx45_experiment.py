"""Native V4.5 bindings. Public DEV and fabricated histories only."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from scripts import ctx43_experiment as native
from scripts import ctx45_protocol as protocol
from scripts.ctx43_trial import PROMPT

FLAG = "ctx45"
METHOD = "b" * 64


def _dev():
    path = Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_cardinality_provenance_and_three_waves():
    cases = []
    for index in range(10):
        for row in _dev():
            row["family"] += f"-mock{index}"
            row["events"][0]["text"] += f"合成样本{index}。"
            cases.append(row)
    for split, batch, flag in (
        ("DEV", cases[:18], FLAG),
        ("HOLDOUT", cases[:100], FLAG),
        ("HOLDOUT", cases, True),
    ):
        with pytest.raises(ValueError, match="size"):
            native._items(batch, split, evidence=flag)
    rows = native._items(cases, "HOLDOUT", evidence=FLAG)
    assert len(rows) == 200
    assert len(set(native.order_slots(len(rows)))) == 1200
    assert all(r["source_provenance"]["study"] == "ctx45-evidence-v1" for r in rows)
    with pytest.raises(ValueError, match="Unbalanced"):
        native._evidence_pairs(rows[:-2], "HOLDOUT", FLAG)
    with pytest.raises(ValueError, match="Invalid evidence source"):
        native._evidence_pairs(rows, "HOLDOUT", True)
    with pytest.raises(ValueError, match="Overlap"):
        native._items(_dev() + cases[20:], "HOLDOUT", evidence=FLAG)
    with pytest.raises(ValueError, match="Separate"):
        native._metadata("HOLDOUT", "REAL_PROVIDER", METHOD, METHOD, evidence=FLAG)


def test_study_tags_and_strict_flag_types():
    def arm(name):
        return NS(variant_metadata={"protocol": name})

    linked, old = arm("ctx45-evidence-v1"), arm("ctx44-evidence-v1")
    assert native._studies([linked], None, None) == (False, FLAG)
    assert native._studies([old], None, None) == (False, True)
    for variants, selection in (([old], FLAG), ([linked], True), ([old, linked], None), ([old], 1)):
        with pytest.raises(ValueError):
            native._studies(variants, None, selection)
    for bad in ("ctx44", "CTX45", 1, 0, None, []):
        with pytest.raises(ValueError):
            native._selection(False, bad)
    with pytest.raises(ValueError):
        native._selection(True, FLAG)


def test_protocol_integration():
    assert protocol.METHOD["version"] == "ctx45-1"
    assert native._arms(False, FLAG) == protocol.ARMS


def test_frozen_method_and_shared_prompt(monkeypatch):
    assert protocol.PROMPT == PROMPT
    for label, strategy in (("baseline", "state"), ("candidate", "linked")):
        assert native._assignment(label, evidence=FLAG) == {"1536": strategy}
        native._evidence_prompt(NS(system_prompt=PROMPT), label, FLAG)
        with pytest.raises(ValueError, match="prompt"):
            native._evidence_prompt(NS(system_prompt=PROMPT + " "), label, FLAG)
    for key in ("prompt", "candidate_prompt"):
        with monkeypatch.context() as patch:
            patch.setitem(protocol.METHOD, key, "0" * 64)
            with pytest.raises(ValueError, match="prompt"):
                native._evidence_prompt(NS(system_prompt=PROMPT), "baseline", FLAG)
    for key in ("arms", "version"):
        with monkeypatch.context() as patch:
            patch.setitem(protocol.METHOD, key, "changed")
            with pytest.raises(ValueError, match="strategies"):
                native._arms(False, FLAG)


def test_driver_study_value_and_contract_binding(monkeypatch):
    @asynccontextmanager
    async def factory():
        yield NS(get=AsyncMock(return_value=NS(status="QUEUED")))

    contracts = [{"arm": "baseline"}, {"arm": "candidate"}]
    report = dict(evidence=FLAG, contracts_hash=native.digest(contracts))
    monkeypatch.setattr(native, "_audit", AsyncMock(return_value=report))
    runner = AsyncMock()
    monkeypatch.setattr(native, "ExperimentRunner", Mock(return_value=runner))
    driver = NS(prepare=lambda *, case_identity: None, method_hash=METHOD, contracts=contracts)
    args = dict(run_id=uuid4(), driver=driver, owner="test", settings=None, method_hash=METHOD)
    for bad in (True, False, 1, "ctx44"):
        driver.evidence = bad
        with pytest.raises(ValueError, match="Driver study"):
            asyncio.run(native.execute(factory, **args))
    driver.evidence = "".join(["ctx", "45"])
    driver.contracts = contracts[::-1]
    with pytest.raises(ValueError, match="wire contracts"):
        asyncio.run(native.execute(factory, **args))
    runner.execute.assert_not_awaited()
    driver.contracts = contracts
    asyncio.run(native.execute(factory, **args))
    runner.execute.assert_awaited_once()


def test_native_readback_and_dispatch(monkeypatch):
    cases = _dev()
    rows = native._items(cases, "DEV", evidence=FLAG)
    workspace, policy = uuid4(), uuid4()
    spec = {
        "runtime": {
            "execution_policy": {
                "mode": "SANDBOX",
                "version_id": str(policy),
                "policy_hash": native.policy_version_hash(native._SANDBOX),
            }
        }
    }
    dataset = NS(
        id=uuid4(),
        workspace_id=workspace,
        status="PUBLISHED",
        schema_version=1,
        content_hash=native.dataset_content_hash(rows),
    )
    common = dict(
        workspace_id=workspace,
        dataset_version_id=dataset.id,
        split="DEV",
        repetitions=3,
        purpose="DEVELOPMENT",
    )
    exp = NS(
        **common,
        id=uuid4(),
        status="READY",
        spec_hash=native.digest(spec),
        spec_json=spec,
        build_sha="a" * 40,
        dataset_schema_version=1,
        dataset_content_hash=dataset.content_hash,
        holdout_exposure_index=None,
    )
    run = NS(
        **common,
        id=uuid4(),
        experiment_id=exp.id,
        status="QUEUED",
        git_commit=exp.build_sha,
        experiment_spec_hash=exp.spec_hash,
        external_execution=None,
        dataset_hash=dataset.content_hash,
        execution_policy_version_id=policy,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy=native._budget("DEV", 1),
        lease_owner="test",
        lease_generation=1,
    )
    metadata = native._metadata("DEV", run.evidence_level, METHOD, None, evidence=FLAG)
    assert metadata["protocol_hash"] == native.digest(protocol.METHOD)
    assert metadata["protocol"] == "ctx45-evidence-v1"
    price, agent = uuid4(), uuid4()
    variants = [
        NS(
            id=uuid4(),
            workspace_id=workspace,
            experiment_id=exp.id,
            ordinal=i,
            label=label,
            pricing_snapshot_id=price,
            agent_version_id=agent,
            resolved_spec_hash="d" * 64,
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
            variant_metadata=dict(metadata, contracts_hash="e" * 64, assignment={"1536": strategy}),
        )
        for i, (label, strategy) in enumerate(protocol.ARMS[1536].items())
    ]
    items = [
        NS(**r, id=uuid4(), workspace_id=workspace, dataset_version_id=dataset.id) for r in rows
    ]
    work = Mock()
    work.scalar = AsyncMock(side_effect=[exp, dataset])
    work.scalars = AsyncMock(side_effect=[variants, items])
    empty = Mock()
    empty.all.return_value = []
    work.execute = AsyncMock(return_value=empty)
    version = NS(resolved_spec_hash="d" * 64, resolved_spec={"model": {}}, system_prompt=PROMPT)
    service = NS(
        _load_agent_version=AsyncMock(return_value=version), verify_ready_bindings=AsyncMock()
    )
    model = Mock()
    monkeypatch.setattr(native, "ExperimentService", lambda: service)
    monkeypatch.setattr(native, "verified_agent_spec", lambda v: v)
    monkeypatch.setattr(native, "_supplement_model", model)
    monkeypatch.setattr(native, "_verify_exposure", AsyncMock())
    report = asyncio.run(native._audit(work, run, "DEV", METHOD))
    assert report["evidence"] == FLAG and report["planned"] == 120 and report["exposures"] == 0
    assert model.call_count == 2
    run.status = "RUNNING"
    for variant in variants:
        slot = NS(
            workspace_id=workspace,
            run_id=run.id,
            variant_id=variant.id,
            item_id=items[0].id,
            owner="test",
            generation=1,
            repetition_index=2,
        )
        args = dict(run=run, variant=variant, item=items[0], case_identity=slot, method_hash=METHOD)
        result = native.trial_kwargs(cases[0], **args)
        assert result["strategy"] == ("linked" if variant.ordinal else "state")
        with pytest.raises(ValueError, match="selection mismatch"):
            native.trial_kwargs(cases[0], **args, evidence=True)
        variant.variant_metadata["assignment"] = {"1536": "witness"}
        with pytest.raises(ValueError, match="variant"):
            native.trial_kwargs(cases[0], **args)
