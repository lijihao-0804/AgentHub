"""Synthetic DEV only. No engine, provider, workspace, or paper access."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from scripts.ctx43_protocol import ARMS, allocate, prefix

from packages.evaluation.datasets import dataset_content_hash
from packages.evaluation.datasets.families import validate_family_splits
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.paired_order import order_slots
from packages.evaluation.reproducibility import case_execution_key
from scripts import ctx43_experiment as native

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


def _fixture():
    cases = _cases()
    run = SimpleNamespace(
        id=uuid4(),
        dataset_version_id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        purpose="DEVELOPMENT",
        split="DEV",
        repetitions=3,
        budget_policy=native._budget("DEV", 1),
        external_execution=None,
        evidence_level="CONTROLLED_SIMULATION",
        status="RUNNING",
        lease_owner="dev",
        lease_generation=3,
    )
    metadata = native._metadata("DEV", run.evidence_level, _METHOD, None)
    variants = [
        SimpleNamespace(
            id=uuid4(),
            experiment_id=run.experiment_id,
            workspace_id=run.workspace_id,
            ordinal=i,
            label=label,
            variant_metadata=dict(
                metadata, assignment=native._assignment(label), contracts_hash="c" * 64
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
        for r in native._items(cases, "DEV")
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


def test_dev_services_queue_without_dispatch_and_bind_the_real_wire(monkeypatch):
    cases = _cases()
    live = SimpleNamespace(user_id=str(uuid4()), workspace_id=str(uuid4()))
    work = object()
    data, experiments, policies = (Mock() for _ in range(3))
    dataset = SimpleNamespace(id=uuid4())
    version = SimpleNamespace(id=uuid4())
    policy = SimpleNamespace(id=uuid4())
    exp = SimpleNamespace(id=uuid4(), build_sha="c" * 40)
    agent_id, price_id = uuid4(), uuid4()
    variants = []
    raw = native._items(cases, "DEV")
    queued = SimpleNamespace(
        id=uuid4(),
        status="QUEUED",
        dataset_version_id=version.id,
        dataset_hash=dataset_content_hash(raw),
        git_commit=exp.build_sha,
        execution_policy_version_id=policy.id,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy=native._budget("DEV", 1),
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
        )
    )
    assert run_id == queued.id
    assert data.create_version.await_args.kwargs["items"] == raw
    data.publish_version.assert_awaited_once_with(
        work, context=live, dataset_id=dataset.id, version_id=version.id, strict=True
    )
    assert experiments.create_experiment.await_args.kwargs["purpose"] == "DEVELOPMENT"
    assert experiments.create_experiment.await_args.kwargs["repetitions"] == 3
    experiments.create_run.assert_awaited_once_with(
        work, context=live, experiment_id=exp.id, commit=False
    )
    assert [v.label for v in variants] == ["baseline", "candidate"]
    assert variants[0].variant_metadata != variants[1].variant_metadata
    assert {v.variant_metadata["contracts_hash"] for v in variants} == {
        native.digest(asyncio.run(native.preflight(cases)))
    }
