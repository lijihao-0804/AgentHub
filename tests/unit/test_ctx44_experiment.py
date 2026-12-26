"""Public DEV and fabricated pairs only. No provider or database connections."""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from scripts import ctx43_experiment as native
from scripts import ctx44_protocol as protocol
from scripts.ctx43_trial import PROMPT
from scripts.ctx44_witness import FOCUS_PROMPT

METHOD = "b" * 64


def _dev():
    path = Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _hundred():
    # Make new synthetic histories, without touching any evaluation packet.
    rows = []
    for index in range(5):
        for row in _dev():
            row["family"] += f"-mock{index}"
            row["events"][0]["text"] += f"合成样本{index}。"
            rows.append(row)
    return rows


def test_paired_publication_and_complete_grid():
    rows = native._items(_hundred(), "HOLDOUT", evidence=True)
    assert len(rows) == 100
    variants = [NS(id=uuid4()), NS(id=uuid4())]
    items = [NS(id=uuid4()) for _ in rows]
    run = NS(id=uuid4(), status="SUCCEEDED", repetitions=3)
    slots = []
    for i, v, rep in native.order_slots(len(rows)):
        identity = (variants[v].id, items[i].id, rep)
        slots.append((*identity, native.case_execution_key(run.id, *identity), "SUCCEEDED"))
    assert native._slot_report(run, variants, items, slots)["succeeded"] == 600
    with pytest.raises(ValueError, match="Incomplete"):
        native._slot_report(run, variants, items, slots[:-1])
    assert native._budget("HOLDOUT", 4)["case_order"] == native.PAIRED_WAVES_V1
    with pytest.raises(ValueError, match="Overlap"):
        native._items(_dev() + _hundred()[20:], "HOLDOUT", evidence=True)


def test_evidence_cardinality_and_conflicting_selection():
    for split, cases in (("DEV", _dev()[:-2]), ("HOLDOUT", _dev())):
        with pytest.raises(ValueError, match="size"):
            native._items(cases, split, evidence=True)
    for other in (True, 1, None):
        with pytest.raises(ValueError):
            native._items(_dev(), "DEV", supplementary=other, evidence=True)
    with pytest.raises(ValueError):
        native._metadata("HOLDOUT", "REAL_PROVIDER", METHOD, METHOD, evidence=True)
    with pytest.raises(ValueError):
        native._metadata("HOLDOUT", "CONTROLLED_SIMULATION", METHOD, "a" * 64, evidence=True)


def test_readback_rejects_shifted_domain_and_broken_pairs():
    rows = native._items(_dev(), "DEV", evidence=True)
    a = rows[0]["source_provenance"]
    twin = next(
        i
        for i, row in enumerate(rows[1:], 1)
        if row["source_provenance"]["family_id"] == a["family_id"]
    )
    for mutation in (
        {"side": a["side"]},
        {"study": native._SUPPLEMENT},
        {"layout": {**a["layout"], "seed": a["layout"]["seed"] + 1}},
        {"layout": {**a["layout"], "window": 4096}},
        {"domain_hash": "c" * 64},
    ):
        changed = deepcopy(rows)
        changed[twin]["source_provenance"].update(mutation)
        with pytest.raises(ValueError):
            native._evidence_pairs(changed, "DEV")
    other = next(
        row["source_provenance"]["domain_hash"]
        for row in rows
        if row["source_provenance"]["domain_hash"] != a["domain_hash"]
    )
    for i in (0, twin):
        rows[i]["source_provenance"]["domain_hash"] = other
    with pytest.raises(ValueError, match="Unbalanced"):
        native._evidence_pairs(rows, "DEV")


def test_system_prompts_are_frozen_per_arm(monkeypatch):
    for arm, prompt, wrong in (
        ("baseline", PROMPT, FOCUS_PROMPT),
        ("candidate", FOCUS_PROMPT, PROMPT),
    ):
        native._evidence_prompt(NS(system_prompt=prompt), arm)
        with pytest.raises(ValueError, match="prompt"):
            native._evidence_prompt(NS(system_prompt=wrong), arm)
    monkeypatch.setitem(protocol.METHOD, "candidate_prompt", native.digest(PROMPT))
    with pytest.raises(ValueError, match="prompt"):
        native._evidence_prompt(NS(system_prompt=FOCUS_PROMPT), "candidate")


def test_trial_infers_study_from_single_variant_and_checks_slot():
    cases = _dev()
    row = native._items(cases, "DEV", evidence=True)[0]
    run = NS(
        id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        evidence_level="CONTROLLED_SIMULATION",
        repetitions=3,
        purpose="DEVELOPMENT",
        budget_policy=native._budget("DEV", 1),
        split="DEV",
        external_execution=None,
        status="RUNNING",
        lease_owner="test",
        lease_generation=2,
    )
    item = NS(
        **row, id=uuid4(), workspace_id=run.workspace_id, dataset_version_id=run.dataset_version_id
    )
    metadata = native._metadata("DEV", run.evidence_level, METHOD, None, evidence=True)
    assert metadata["protocol_hash"] == native.digest(protocol.METHOD)
    for ordinal, (label, strategy) in enumerate(protocol.ARMS[1536].items()):
        variant = NS(
            id=uuid4(),
            workspace_id=run.workspace_id,
            experiment_id=run.experiment_id,
            ordinal=ordinal,
            label=label,
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
            variant_metadata=dict(metadata, assignment={"1536": strategy}, contracts_hash="c" * 64),
        )
        slot = NS(
            workspace_id=run.workspace_id,
            run_id=run.id,
            variant_id=variant.id,
            item_id=item.id,
            owner="test",
            generation=2,
            repetition_index=2,
        )
        args = dict(run=run, variant=variant, item=item, case_identity=slot, method_hash=METHOD)
        inferred = native.trial_kwargs(cases[0], **args)
        assert inferred == native.trial_kwargs(cases[0], **args, evidence=True)
        assert inferred == dict(row["source_provenance"]["layout"], strategy=strategy)
        with pytest.raises(ValueError):
            native.trial_kwargs(cases[0], **args, evidence=False)
        with pytest.raises(ValueError):
            native.trial_kwargs(cases[1], **args)
        variant.variant_metadata["assignment"] = {"1536": "full"}
        with pytest.raises(ValueError):
            native.trial_kwargs(cases[0], **args)


def test_execute_requires_exact_dev_contracts(monkeypatch):
    contracts = asyncio.run(protocol.preflight(_dev()))
    assert len(contracts) == 40
    work = AsyncMock()
    work.get.return_value = NS(status="QUEUED")

    @asynccontextmanager
    async def factory():
        yield work

    report = dict(evidence=True, contracts_hash=native.digest(contracts))
    audit = AsyncMock(return_value=report)
    monkeypatch.setattr(native, "_audit", audit)
    runner = AsyncMock()
    monkeypatch.setattr(native, "ExperimentRunner", Mock(return_value=runner))
    driver = NS(prepare=lambda *, case_identity: None, method_hash=METHOD, evidence=True)
    args = dict(
        run_id=uuid4(),
        driver=driver,
        owner="test",
        settings=None,
        method_hash=METHOD,
        evidence=True,
    )
    for bad in (None, contracts[::-1]):
        driver.contracts = bad
        with pytest.raises(ValueError, match="wire contracts"):
            asyncio.run(native.execute(factory, **args))
    runner.execute.assert_not_awaited()
    driver.contracts = contracts
    driver.evidence = False
    with pytest.raises(ValueError, match="Driver study"):
        asyncio.run(native.execute(factory, **args))
    driver.evidence = True
    asyncio.run(native.execute(factory, **args))
    assert audit.await_args.kwargs["evidence"] is True
    runner.execute.assert_awaited_once()


def test_publish_and_readback_recheck_resolved_prompt_and_model(monkeypatch):
    workspace, policy, price = uuid4(), uuid4(), uuid4()
    live = NS(user_id=str(uuid4()), workspace_id=str(workspace))
    work, service, data, policies = (Mock() for _ in range(4))
    cases = _dev()
    rows = native._items(cases, "DEV", evidence=True)
    dataset = NS(
        id=uuid4(),
        workspace_id=workspace,
        status="PUBLISHED",
        schema_version=1,
        content_hash=native.dataset_content_hash(rows),
    )
    items = [
        NS(id=uuid4(), workspace_id=workspace, dataset_version_id=dataset.id, **r) for r in rows
    ]
    spec = {
        "runtime": {
            "execution_policy": dict(
                mode="SANDBOX",
                version_id=str(policy),
                policy_hash=native.policy_version_hash(native._SANDBOX),
            )
        }
    }
    exp = NS(
        id=uuid4(),
        workspace_id=workspace,
        status="READY",
        dataset_version_id=dataset.id,
        dataset_content_hash=dataset.content_hash,
        dataset_schema_version=1,
        spec_hash=native.digest(spec),
        spec_json=spec,
        build_sha="a" * 40,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=3,
        holdout_exposure_index=None,
    )
    run = NS(
        id=uuid4(),
        workspace_id=workspace,
        status="QUEUED",
        experiment_id=exp.id,
        dataset_version_id=dataset.id,
        dataset_hash=dataset.content_hash,
        experiment_spec_hash=exp.spec_hash,
        git_commit=exp.build_sha,
        execution_policy_version_id=policy,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=3,
        external_execution=None,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy=native._budget("DEV", 1),
    )
    agents = {
        uuid4(): NS(
            system_prompt=prompt,
            knowledge_bindings=(),
            wiki_binding=None,
            resolved_spec={"model": {"name": "same"}},
            resolved_spec_hash=native.digest(prompt),
        )
        for prompt in (PROMPT, FOCUS_PROMPT)
    }
    baseline, candidate = agents
    variants = []

    @asynccontextmanager
    async def publication(session, context):
        yield work, live

    async def add_variant(session, **kw):
        variant = NS(
            id=uuid4(),
            workspace_id=workspace,
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
            resolved_spec_hash=agents[kw["agent_version_id"]].resolved_spec_hash,
            **kw,
        )
        variants.append(variant)
        return variant

    monkeypatch.setattr(native, "_publication", publication)
    monkeypatch.setattr(native, "_disjoint", AsyncMock())
    monkeypatch.setattr(native, "ExperimentService", lambda: service)
    monkeypatch.setattr(native, "EvaluationDatasetService", lambda: data)
    monkeypatch.setattr(native, "EvaluationPolicyService", lambda work: policies)
    monkeypatch.setattr(native, "verified_agent_spec", lambda version: version)
    model_check = Mock()
    monkeypatch.setattr(native, "_supplement_model", model_check)
    data.create_dataset = AsyncMock(return_value=NS(id=uuid4()))
    data.create_version = data.publish_version = AsyncMock(return_value=dataset)
    policies.create_draft = policies.publish = AsyncMock(return_value=NS(id=policy))
    service._load_agent_version = AsyncMock(side_effect=lambda work, ws, key: agents[key])
    service.create_experiment = service.finalize_experiment = AsyncMock(return_value=exp)
    service.add_variant = add_variant
    service.create_run = AsyncMock(return_value=(run, None))
    service.get_run = AsyncMock(return_value=(run, None))
    service.list_variants = service.verify_release_variants = AsyncMock(return_value=variants)
    service.verify_ready_bindings = AsyncMock()
    work.scalar = AsyncMock(side_effect=[exp, dataset] * 4)
    work.scalars = AsyncMock(side_effect=[variants, items] * 3 + [variants])
    empty = Mock()
    empty.all.return_value = []
    work.execute = AsyncMock(return_value=empty)
    params = dict(method_hash=METHOD, evidence=True)
    create = dict(
        baseline_version_id=baseline,
        candidate_version_id=candidate,
        pricing_snapshot_id=price,
        build_sha=exp.build_sha,
        **params,
    )
    with pytest.raises(ValueError, match="prompt"):
        asyncio.run(
            native.create_run(None, live, cases, **(create | {"candidate_version_id": baseline}))
        )
    data.create_dataset.assert_not_awaited()
    model_check.reset_mock()
    assert asyncio.run(native.create_run(None, live, cases, **create)) == run.id
    assert data.publish_version.await_args.kwargs["strict"] is True
    assert model_check.call_count == 4
    for kwargs in (params, dict(method_hash=METHOD)):
        report = asyncio.run(native.verify_run(None, live, run_id=run.id, **kwargs))
        assert report["evidence"] and report["planned"] == 120 and report["exposures"] == 0
        assert report["contracts_hash"] == native.digest(asyncio.run(protocol.preflight(cases)))
    with pytest.raises(ValueError, match="selection mismatch"):
        asyncio.run(
            native.verify_run(None, live, run_id=run.id, method_hash=METHOD, evidence=False)
        )
    agents[candidate].system_prompt = PROMPT
    with pytest.raises(ValueError, match="prompt"):
        asyncio.run(native.verify_run(None, live, run_id=run.id, **params))
