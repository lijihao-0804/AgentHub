"""Synthetic DEV only. No engine, provider, workspace, or paper access."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.evaluation.datasets import dataset_content_hash
from packages.evaluation.datasets.families import validate_family_splits
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.paired_order import order_slots
from packages.evaluation.reproducibility import case_execution_key
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
)
from scripts import ctx43_experiment as native
from scripts.ctx43_protocol import ARMS, allocate, prefix

_METHOD = "d" * 64


def _cases(count=2):
    cases = []
    for i in range(count):
        for side, value in (("a", "元青"), ("b", "灰绿")):
            cases.append(
                dict(
                    family=f"demo-sample{i}",
                    side=side,
                    domain="demo",
                    object=f"R{i}",
                    events=[
                        {"id": "e1", "kind": "policy", "text": "以最新登记为准。"},
                        {"id": "e2", "kind": "memory", "text": "旧稿记录为红色。"},
                        {"id": "e3", "kind": "source", "text": f"登记编号为第{i}号。"},
                        {"id": "e4", "kind": "state", "text": f"现登记为{value}。"},
                    ],
                    question="请逐字填写当前颜色。",
                    authority=False,
                    receipt="clear",
                    gold=dict(
                        action="answer",
                        values=[value],
                        groups=[["e4"]],
                        forbidden=["e2"],
                        reason="隐私侧比对依据",
                    ),
                )
            )
    return cases


def _supplement():
    cases = _cases(5)
    for i, domain in enumerate(("education", "ledger", "memory", "refund", "research")):
        for row in cases[i * 2 : i * 2 + 2]:
            row.update(domain=domain, family=f"{domain}-paired")
    return cases


def _fixture(*, supplementary=False):
    cases = _supplement() if supplementary else _cases()
    run = SimpleNamespace(
        id=uuid4(),
        dataset_version_id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        purpose="DEVELOPMENT",
        split="DEV",
        repetitions=1 if supplementary else 3,
        budget_policy=native._budget("DEV", 2 if supplementary else 1, supplementary=supplementary),
        external_execution=None,
        evidence_level="CONTROLLED_SIMULATION",
        status="RUNNING",
        lease_owner="dev",
        lease_generation=3,
    )
    metadata = native._metadata(
        "DEV", run.evidence_level, _METHOD, None, supplementary=supplementary
    )
    variants = [
        SimpleNamespace(
            id=uuid4(),
            experiment_id=run.experiment_id,
            workspace_id=run.workspace_id,
            ordinal=i,
            label=label,
            variant_metadata=dict(
                metadata,
                assignment=native._assignment(label, supplementary=supplementary),
                contracts_hash="c" * 64,
            ),
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
        )
        for i, label in enumerate(("baseline", "candidate"))
    ]
    items = [
        SimpleNamespace(
            **r,
            id=uuid4(),
            workspace_id=run.workspace_id,
            dataset_version_id=run.dataset_version_id,
        )
        for r in native._items(cases, "DEV", supplementary=supplementary)
    ]
    return cases, run, variants, items


def _bound(run, variant, item, repeat=0):
    return dict(
        run=run,
        variant=variant,
        item=item,
        method_hash=_METHOD,
        case_identity=CaseExecutionIdentity(
            workspace_id=run.workspace_id,
            run_id=run.id,
            case_id=uuid4(),
            variant_id=variant.id,
            item_id=item.id,
            repetition_index=repeat,
            owner=run.lease_owner,
            generation=run.lease_generation,
        ),
    )


def test_private_labels_never_enter_native_input_and_changes_rebind_dataset():
    cases = _cases()
    original = deepcopy(cases)
    rows = native._items(cases, "DEV")
    validate_family_splits(rows, strict=True)
    assert original == cases
    assert {r["ordinal"] for r in rows} == set(range(4))
    assert all(r["category"] == "PREFIX_REGRESSION" for r in rows)
    for row in rows:
        public = row["input"]
        assert set(public) == {"prefix_messages", "prefix_observations", "state_snapshot"}
        assert set(public["state_snapshot"]) == {"object"}
        assert len(public["prefix_observations"]) == 4 + row["source_provenance"]["layout"]["noise"]
        assert all(
            set(e) == {"id", "kind", "text"} and e["id"].startswith("e")
            for e in public["prefix_observations"]
        )
        assert "隐私侧比对依据" not in str(row)
    cases[0]["gold"]["reason"] = "修订评审依据"
    changed = native._items(cases, "DEV")
    assert changed[0]["input"] == rows[0]["input"]
    assert dataset_content_hash(changed) != dataset_content_hash(rows)


def test_native_args_exactly_match_independent_allocation_and_embedded_snapshot():
    cases, run, variants, items = _fixture()
    allocation = allocate(cases)
    assert {layout["window"] for layout in allocation.values()} == {960, 4096}
    for i, v, wave in order_slots(len(items)):
        case, item, variant = cases[i], items[i], variants[v]
        layout = allocation[case["family"]]
        kw = native.trial_kwargs(case, **_bound(run, variant, item, wave))
        assert kw == {**layout, "strategy": ARMS[layout["window"]][variant.label]}
        events = prefix(case, **{k: layout[k] for k in ("position", "noise", "seed")})
        assert native.digest(events) == item.source_provenance["snapshot_hash"]


@pytest.mark.parametrize(
    "change",
    [
        "sidecar",
        "gold",
        "snapshot",
        "public",
        "seed",
        "method",
        "lease",
        "item",
        "variant",
        "wave",
        "wrong_split",
        "external",
    ],
)
def test_reject_wrong_slot_or_frozen_material(change):
    cases, run, variants, items = _fixture()
    item = items[0]
    kw = _bound(run, variants[0], item, int(change == "wave") * 3)
    case = cases[0]
    if change == "sidecar":
        case = cases[1]
    elif change == "gold":
        case["gold"]["values"] = ["替换"]
    elif change == "snapshot":
        item.source_provenance["snapshot_hash"] = "0" * 64
    elif change == "public":
        item.input["prefix_observations"].pop()
    elif change == "seed":
        item.source_provenance["layout"]["seed"] += 1
    elif change == "method":
        kw["method_hash"] = "e" * 64
    elif change == "lease":
        run.lease_generation += 1
    elif change == "item":
        item.id = uuid4()
    elif change == "variant":
        kw["variant"] = variants[1]
    elif change == "wrong_split":
        run.purpose = "RELEASE_GATE"
    elif change == "external":
        run.external_execution = {}
    with pytest.raises(ValueError):
        native.trial_kwargs(case, **kw)


def test_native_schedule_and_slot_reconciliation_on_eighty_synthetic_dev_rows():
    rows = native._items(_cases(40), "DEV")
    assert dataset_content_hash(rows)
    run = SimpleNamespace(id=uuid4(), status="QUEUED")
    variants = [SimpleNamespace(id=uuid4()) for _ in range(2)]
    items = [SimpleNamespace(id=uuid4()) for _ in rows]
    assert native._slot_report(run, variants, items, [])["planned"] == 480
    run.status = "SUCCEEDED"
    slots = []
    for i, v, wave in order_slots(len(rows)):
        identity = variants[v].id, items[i].id, wave
        slots.append((*identity, case_execution_key(run.id, *identity), "SUCCEEDED"))
    assert native._slot_report(run, variants, items, slots)["succeeded"] == 480
    for bad in (
        slots[:-1],
        slots[1:] + slots[-1:],
        [(*slots[0][:3], "wrong", "SUCCEEDED")],
        [(*slots[0][:4], "FAILED"), *slots[1:]],
    ):
        with pytest.raises(ValueError):
            native._slot_report(run, variants, items, bad)


def test_no_implicit_live_split_driver_or_exposure():
    assert "holdout_max_exposures" not in native._budget("DEV", 1)
    assert native._budget("HOLDOUT", 1)["holdout_max_exposures"] == 1
    for split, evidence, review in (
        ("HOLDOUT", "CONTROLLED_SIMULATION", None),
        ("HOLDOUT", "REAL_PROVIDER", None),
        ("DEV", "CONTROLLED_SIMULATION", "a" * 64),
    ):
        with pytest.raises(ValueError):
            native._metadata(split, evidence, _METHOD, review)
    with pytest.raises(ValueError, match="driver"):
        asyncio.run(
            native.execute(
                None,
                run_id=uuid4(),
                driver=None,
                owner="dev",
                settings=None,
                method_hash=_METHOD,
            )
        )


@pytest.mark.parametrize("supplementary", [False, True])
def test_dev_services_queue_without_dispatch_and_bind_the_real_wire(monkeypatch, supplementary):
    cases = _supplement() if supplementary else _cases()
    live = SimpleNamespace(user_id=str(uuid4()), workspace_id=str(uuid4()))
    work = object()
    data, experiments, policies = (Mock() for _ in range(3))
    dataset = SimpleNamespace(id=uuid4())
    version = SimpleNamespace(id=uuid4())
    policy = SimpleNamespace(id=uuid4())
    exp = SimpleNamespace(id=uuid4(), build_sha="c" * 40)
    agent_id, price_id = uuid4(), uuid4()
    variants = []
    raw = native._items(cases, "DEV", supplementary=supplementary)
    queued = SimpleNamespace(
        id=uuid4(),
        status="QUEUED",
        dataset_version_id=version.id,
        dataset_hash=dataset_content_hash(raw),
        git_commit=exp.build_sha,
        execution_policy_version_id=policy.id,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy=native._budget("DEV", 2 if supplementary else 1, supplementary=supplementary),
    )

    @asynccontextmanager
    async def publication(session, context):
        yield work, live

    async def add_variant(session, **kwargs):
        variant = SimpleNamespace(id=uuid4(), **kwargs)
        variants.append(variant)
        return variant

    data.create_dataset = AsyncMock(return_value=dataset)
    data.create_version = AsyncMock(return_value=version)
    data.publish_version = AsyncMock(return_value=version)
    policies.create_draft = AsyncMock(return_value=policy)
    policies.publish = AsyncMock(return_value=policy)
    experiments._load_agent_version = AsyncMock(
        return_value=SimpleNamespace(resolved_spec={"model": {"model": "fixture"}})
    )
    experiments.create_experiment = AsyncMock(return_value=exp)
    experiments.add_variant = add_variant
    experiments.finalize_experiment = AsyncMock(return_value=exp)
    experiments.create_run = AsyncMock(return_value=(queued, None))
    experiments.verify_release_variants = AsyncMock(return_value=variants)
    monkeypatch.setattr(native, "_publication", publication)
    monkeypatch.setattr(native, "_disjoint", AsyncMock())
    monkeypatch.setattr(native, "_audit", AsyncMock())
    monkeypatch.setattr(native, "EvaluationDatasetService", lambda: data)
    monkeypatch.setattr(native, "EvaluationPolicyService", lambda session: policies)
    monkeypatch.setattr(native, "ExperimentService", lambda: experiments)
    monkeypatch.setattr(
        native,
        "verified_agent_spec",
        lambda _: SimpleNamespace(knowledge_bindings=(), wiki_binding=None),
    )
    run_id = asyncio.run(
        native.create_run(
            None,
            live,
            cases,
            baseline_version_id=agent_id,
            candidate_version_id=agent_id,
            pricing_snapshot_id=price_id,
            build_sha=exp.build_sha,
            method_hash=_METHOD,
            supplementary=supplementary,
        )
    )
    assert run_id == queued.id
    assert data.create_version.await_args.kwargs["items"] == raw
    data.publish_version.assert_awaited_once_with(
        work, context=live, dataset_id=dataset.id, version_id=version.id, strict=True
    )
    assert experiments.create_experiment.await_args.kwargs["purpose"] == "DEVELOPMENT"
    assert experiments.create_experiment.await_args.kwargs["repetitions"] == (
        1 if supplementary else 3
    )
    assert experiments.create_experiment.await_args.kwargs["budget_policy"] == queued.budget_policy
    experiments.create_run.assert_awaited_once_with(
        work, context=live, experiment_id=exp.id, commit=False
    )
    assert [v.label for v in variants] == ["baseline", "candidate"]
    assert variants[0].variant_metadata != variants[1].variant_metadata
    preflight = native.protocol.supplement_preflight if supplementary else native.preflight
    assert {v.variant_metadata["contracts_hash"] for v in variants} == {
        native.digest(asyncio.run(preflight(cases)))
    }
    assert native._study(variants, None) is supplementary


def test_supplement_requires_five_distinct_paired_domains_and_its_own_review():
    cases = _supplement()
    with pytest.raises(ValueError):
        native._items(cases, "HOLDOUT")
    for invalid in (cases[:-2], cases + cases[:2], _cases(5)):
        with pytest.raises(ValueError):
            native._items(invalid, "DEV", supplementary=True)
    rows = native._items(cases, "DEV", supplementary=True)
    assert all(r["source_provenance"]["source_kind"] == "ctx43" for r in rows)
    assert all("side" not in r["input"] and "study" not in r["input"] for r in rows)
    for mutation in ({"side": "a"}, {"layout": {"window": 960}}, {"domain_hash": "a" * 64}):
        changed = deepcopy(rows)
        changed[1]["source_provenance"].update(mutation)
        with pytest.raises(ValueError):
            native._supplement_pairs(changed)
    for bad in (None, _METHOD, "bad"):
        with pytest.raises(ValueError):
            native._metadata("HOLDOUT", "REAL_PROVIDER", _METHOD, bad, supplementary=True)
    meta = native._metadata("HOLDOUT", "REAL_PROVIDER", _METHOD, "a" * 64, supplementary=True)
    assert meta["protocol_hash"] == native.digest(native.protocol.SUPPLEMENT_METHOD)
    assert meta["protocol"] != "ctx43"
    assert native._budget("HOLDOUT", 2, supplementary=True) == {
        "max_concurrency": 2,
        "case_timeout_seconds": 180,
        "holdout_max_exposures": 1,
    }
    for invalid in (1, 3, True):
        with pytest.raises(ValueError):
            native._budget("HOLDOUT", invalid, supplementary=True)


def test_supplement_native_slots_and_invocation_do_not_relax_main():
    cases, run, variants, items = _fixture(supplementary=True)
    layouts = native.protocol.supplement_layout(cases)
    report = []
    for case, item in zip(cases, items, strict=True):
        for variant in variants:
            kw = _bound(run, variant, item)
            assert native.trial_kwargs(case, **kw) == {
                **layouts[case["family"]],
                "strategy": "full" if variant.ordinal == 0 else "selective",
            }
            with pytest.raises(ValueError):
                native.trial_kwargs(case, **kw, supplementary=False)
            with pytest.raises(ValueError):
                native.trial_kwargs(case, **_bound(run, variant, item, repeat=1))
            identity = (variant.id, item.id, 0)
            report.append((*identity, case_execution_key(run.id, *identity), "SUCCEEDED"))
    run.status = "SUCCEEDED"
    counts = native._slot_report(run, variants, items, report, supplementary=True)
    assert counts["planned"] == counts["slots"] == counts["succeeded"] == 20
    for wrong in (report[:-1], report + report[:1]):
        with pytest.raises(ValueError):
            native._slot_report(run, variants, items, wrong, supplementary=True)
    with pytest.raises(ValueError):
        native._slot_report(run, variants, items, report)
    main, primary, arms, rows = _fixture()
    primary.repetitions = 1
    primary.budget_policy = run.budget_policy
    with pytest.raises(ValueError):
        native.trial_kwargs(main[0], **_bound(primary, arms[0], rows[0]))
    with pytest.raises(ValueError):
        native._study([arms[0], variants[1]], None)
    with pytest.raises(ValueError):
        native._check_variant(run, arms[0], _METHOD, supplementary=True)


def test_supplement_checks_real_offline_wire_policy_before_exposure():
    caps = ModelCapabilities(
        reasoning_mode="off",
        reasoning_modes=("off", "low"),
        gateway_adapter="native",
        max_output_tokens=160,
        max_context_tokens=4096,
        streaming=True,
    )
    primary = ResolvedModelExecutionProfile(
        id=uuid4(),
        workspace_id=uuid4(),
        provider_credential_id=uuid4(),
        provider="openai-compatible",
        model="deepseek-v4.1-flash-1214",
        temperature=Decimal(0),
        max_tokens=160,
        timeout_seconds=Decimal(45),
        capabilities=caps,
        provider_egress=ProviderEgress(
            "provider_egress_v1", "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        ),
    )
    plan = ResolvedModelExecutionPlan(primary=primary, retry_policy=RetryPolicy(max_attempts=1))
    native._supplement_model(SimpleNamespace(model_plan=plan))
    for bad in (
        replace(primary, temperature=Decimal("0.01")),
        replace(primary, max_tokens=161),
        replace(primary, max_tokens=159),
        replace(primary, model="deepseek-v4.1-flash-1017"),
        replace(primary, capabilities=replace(caps, reasoning_mode="low")),
        replace(primary, provider_egress=None),
        replace(primary, provider_egress=ProviderEgress("provider_egress_v1", None)),
    ):
        with pytest.raises(ValueError):
            native._supplement_model(SimpleNamespace(model_plan=replace(plan, primary=bad)))


def test_dev_readback_detects_study_from_scoped_rows_without_observations(monkeypatch):
    _, run, variants, items = _fixture(supplementary=True)
    run.execution_policy_version_id = uuid4()
    run.git_commit = "b" * 40
    run.status = "QUEUED"
    run.dataset_hash = dataset_content_hash(
        [{k: getattr(x, k) for k in native._ROW} for x in items]
    )
    price = uuid4()
    for variant in variants:
        variant.pricing_snapshot_id = price
    policy = dict(
        mode="SANDBOX",
        version_id=str(run.execution_policy_version_id),
        policy_hash=native.policy_version_hash(native._SANDBOX),
    )
    spec = {"runtime": {"execution_policy": policy}}
    run.experiment_spec_hash = native.digest(spec)
    experiment = SimpleNamespace(
        id=run.experiment_id,
        workspace_id=run.workspace_id,
        status="READY",
        dataset_version_id=run.dataset_version_id,
        dataset_content_hash=run.dataset_hash,
        dataset_schema_version=1,
        spec_hash=run.experiment_spec_hash,
        spec_json=spec,
        build_sha=run.git_commit,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=1,
        holdout_exposure_index=None,
    )
    dataset = SimpleNamespace(
        id=run.dataset_version_id,
        workspace_id=run.workspace_id,
        status="PUBLISHED",
        schema_version=1,
        content_hash=run.dataset_hash,
    )
    live = SimpleNamespace(workspace_id=str(run.workspace_id))
    work = Mock()
    service = Mock()
    service.get_run = AsyncMock(return_value=(run, None))
    service.list_variants = AsyncMock(return_value=variants)
    service.verify_ready_bindings = AsyncMock()
    service.verify_release_variants = AsyncMock()

    @asynccontextmanager
    async def publication(session, context):
        yield work, live

    monkeypatch.setattr(native, "_publication", publication)
    monkeypatch.setattr(native, "ExperimentService", lambda: service)
    empty = Mock()
    empty.all.return_value = []
    work.scalar = AsyncMock(side_effect=[experiment, dataset])
    work.scalars = AsyncMock(side_effect=[variants, items])
    work.execute = AsyncMock(return_value=empty)
    args = dict(run_id=run.id, method_hash=_METHOD)
    report = asyncio.run(native.verify_run(None, live, **args))
    assert report["supplementary"] and report["planned"] == 20
    assert report["slots"] == report["exposures"] == 0
    service.verify_ready_bindings.assert_awaited_once()
    for reader in (work.scalar, work.scalars, work.execute):
        for call in reader.await_args_list:
            stmt = call.args[0]
            assert stmt.is_select and run.workspace_id in stmt.compile().params.values()
    last = work.execute.await_args.args[0]
    assert "observation" not in last.selected_columns.keys()
    assert run.id in last.compile().params.values()
    with pytest.raises(ValueError, match="selection mismatch"):
        asyncio.run(native.verify_run(None, live, **args, supplementary=False))
    live.workspace_id = str(uuid4())
    with pytest.raises(ValueError, match="workspace"):
        asyncio.run(native.verify_run(None, live, **args))
