"""Native paired PostgreSQL publication for ctx43. No provider or paper I/O on import.

The caller owns the outer transaction, private reviewed packet, spend controls
and explicit driver. Use an isolated worker pool: a generic prefix worker cannot
reconstruct the private task or score its effect.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from inspect import signature
from re import fullmatch
from uuid import UUID

from scripts.ctx43_gateway import MODEL
from scripts.ctx43_panel import development
from scripts.ctx43_protocol import ARMS, METHOD, allocate, prefix, preflight
from scripts.ctx43_trial import RESERVE
from scripts.ctx43_wire import prepare
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import verified_agent_spec
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.datasets import (
    EvaluationDatasetService,
    dataset_content_hash,
    validate_dataset_items,
)
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    EvaluationHoldoutBudget,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1, REPETITIONS, order_slots
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.reproducibility import case_execution_key
from packages.evaluation.runner import ExperimentRunner
from scripts.eval41_experiment import _publication, _verify_exposure

_SOURCE = "ctx43"
_LABELS = ("baseline", "candidate")
_PURPOSE = {"DEV": "DEVELOPMENT", "HOLDOUT": "HOLDOUT_VALIDATION"}
_SANDBOX = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
_ROW = (
    "case_key",
    "category",
    "ordinal",
    "split",
    "input",
    "expected",
    "source_provenance",
    "tags",
)


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _hash(value) -> bool:
    return type(value) is str and fullmatch("[0-9a-f]{64}", value) is not None


def _identities(case: dict) -> tuple[str, str]:
    family = digest(normalized_identity(case["family"]))
    history = [[e["kind"], normalized_identity(e["text"])] for e in case["events"]]
    return family, digest(history)


def _row(case: dict, ordinal: int, split: str, layout: dict) -> dict:
    window, seed = layout["window"], layout["seed"]
    _require(
        set(layout) == {"seed", "noise", "position", "window"}
        and type(window) is int
        and window in ARMS
        and type(seed) is int,
        "Invalid history assignment",
    )
    events = prefix(case, position=layout["position"], noise=layout["noise"], seed=seed)
    public, _ = prepare(case, events, seed=seed, stable_layout=True)
    family, history = _identities(case)
    return {
        "case_key": f"ctx43-{ordinal}",
        "category": "PREFIX_REGRESSION",
        "ordinal": ordinal,
        "split": split,
        "input": {
            "prefix_messages": [{"role": "user", "content": public["question"]}],
            "prefix_observations": public["events"],
            "state_snapshot": {"object": public["object"]},
        },
        "expected": {"acceptable_actions": [case["gold"]["action"]]},
        "tags": [_SOURCE, "synthetic"],
        "source_provenance": {
            "source_kind": _SOURCE,
            "source_id": digest(case),
            "family_id": family,
            "source_group_id": family,
            "prompt_hash": history,
            "layout": dict(layout),
            "snapshot_hash": digest(events),
        },
    }


def _items(cases: list[dict], split: str) -> list[dict]:
    cases = deepcopy(cases)
    _require(split in _PURPOSE, "Invalid split")
    if split == "HOLDOUT":
        _require(len(cases) == 80, "Formal publication requires the full packet")
    layouts = allocate(cases)
    if split == "HOLDOUT":
        # Published DEV may be a local artifact even in a fresh PostgreSQL database.
        seen = {key for row in development() for key in _identities(row)}
        _require(
            all(seen.isdisjoint(_identities(row)) for row in cases),
            "Overlap with reviewed development data",
        )
    return validate_dataset_items(
        [_row(case, i, split, layouts[case["family"]]) for i, case in enumerate(cases)]
    )


async def _disjoint(work, workspace_id, rows):
    # The native cap is per version. Serialize duplicate publication across versions.
    await work.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{_SOURCE}:{workspace_id}"},
    )
    item = EvaluationDatasetItem
    source = item.source_provenance
    keys = [row["source_provenance"] for row in rows]
    stmt = select(item.id).where(
        item.workspace_id == workspace_id,
        source["source_kind"].astext == _SOURCE,
        or_(
            source["family_id"].astext.in_([k["family_id"] for k in keys]),
            source["prompt_hash"].astext.in_([k["prompt_hash"] for k in keys]),
        ),
    )
    if rows[0]["split"] == "DEV":
        stmt = stmt.where(item.split == "HOLDOUT")
    _require(await work.scalar(stmt.limit(1)) is None, "Prior family or history overlap")


def _budget(split, concurrency):
    _require(type(concurrency) is int and 1 <= concurrency <= 32, "Invalid concurrency")
    policy = dict(max_concurrency=concurrency, case_timeout_seconds=180, case_order=PAIRED_WAVES_V1)
    if split == "HOLDOUT":
        policy["holdout_max_exposures"] = 1
    return policy


def _metadata(split, evidence, method_hash, review_hash):
    _require(split in _PURPOSE and _hash(method_hash), "Invalid split or method digest")
    if split == "HOLDOUT":
        _require(evidence == "REAL_PROVIDER" and _hash(review_hash), "Formal review required")
    else:
        _require(
            evidence in ("CONTROLLED_SIMULATION", "REAL_PROVIDER") and review_hash is None,
            "Invalid DEV evidence",
        )
    return dict(
        protocol=_SOURCE,
        method_hash=method_hash,
        review_hash=review_hash,
        protocol_hash=digest(METHOD),
        scorer="ctx43_trial",
        layout_version=1,
    )


def _check_run(run, split):
    _require(
        split in _PURPOSE
        and run.split == split
        and run.purpose == _PURPOSE[split]
        and run.external_execution is None
        and run.repetitions == REPETITIONS
        and digest(run.budget_policy)
        == digest(_budget(split, run.budget_policy["max_concurrency"])),
        "Unexpected native run or split",
    )


def _assignment(label):
    # Native variant_hash does not include label/ordinal. Distinguish arms even
    # when they share the exact same published model and immutable AgentVersion.
    return {str(window): arms[label] for window, arms in ARMS.items()}


def _check_variant(run, variant, method_hash):
    metadata = variant.variant_metadata
    expected = _metadata(run.split, run.evidence_level, method_hash, metadata.get("review_hash"))
    _require(
        variant.workspace_id == run.workspace_id
        and variant.experiment_id == run.experiment_id
        and variant.ordinal in (0, 1)
        and variant.label == _LABELS[variant.ordinal]
        and metadata.get("assignment") == _assignment(variant.label)
        and _hash(metadata.get("contracts_hash"))
        and not variant.effective_knowledge_snapshots
        and not variant.effective_wiki_publications
        and all(k in metadata and metadata[k] == v for k, v in expected.items()),
        "Unexpected ctx43 variant",
    )


def trial_kwargs(case: dict, *, run, variant, item, case_identity, method_hash: str) -> dict:
    """Verify the private sidecar and full reconstructed prefix before dispatch."""
    _check_run(run, run.split)
    _check_variant(run, variant, method_hash)
    slot = case_identity
    _require(
        slot.workspace_id == run.workspace_id == item.workspace_id
        and slot.run_id == run.id
        and slot.variant_id == variant.id
        and slot.item_id == item.id
        and slot.owner == run.lease_owner
        and slot.generation == run.lease_generation
        and type(slot.repetition_index) is int
        and 0 <= slot.repetition_index < REPETITIONS
        and item.dataset_version_id == run.dataset_version_id
        and run.status == "RUNNING",
        "Case outside active native run",
    )
    layout = item.source_provenance["layout"]
    expected = _row(case, item.ordinal, run.split, layout)
    _require(
        digest(expected) == digest({k: getattr(item, k) for k in _ROW}),
        "Private case or embedded history mismatch",
    )
    return {**layout, "strategy": ARMS[layout["window"]][variant.label]}


async def create_run(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    cases: list[dict],
    *,
    baseline_version_id: UUID,
    candidate_version_id: UUID,
    pricing_snapshot_id: UUID,
    build_sha: str,
    method_hash: str,
    split: str = "DEV",
    evidence_level: str = "CONTROLLED_SIMULATION",
    review_hash: str | None = None,
    max_concurrency: int = 1,
) -> UUID:
    """Publish and flush one run. Caller commits the outer PG transaction before dispatch."""
    versions = (baseline_version_id, candidate_version_id)
    _require(
        all(isinstance(v, UUID) for v in (*versions, pricing_snapshot_id))
        and type(build_sha) is str
        and fullmatch("[0-9a-f]{40}", build_sha) is not None,
        "Invalid version, price or build",
    )
    metadata = _metadata(split, evidence_level, method_hash, review_hash)
    budget = _budget(split, max_concurrency)
    cases = deepcopy(cases)
    rows = _items(cases, split)
    content = dataset_content_hash(rows)
    contracts = await preflight(cases)
    _require(
        len(contracts) == 2 * len(rows)
        and all(
            c["arm"] == _LABELS[i % 2]
            and c["prefix"] == rows[i // 2]["source_provenance"]["snapshot_hash"]
            and c["window"] == rows[i // 2]["source_provenance"]["layout"]["window"]
            and _hash(c["wire"])
            for i, c in enumerate(contracts)
        ),
        "Unmatched preflight contracts",
    )
    metadata["contracts_hash"] = digest(contracts)
    name = f"{_SOURCE}-{split}-{content}"
    async with _publication(session, context) as (work, live):
        workspace = UUID(live.workspace_id)
        service = ExperimentService()
        service._require_read(live)
        await _disjoint(work, workspace, rows)
        models = set()
        for version_id in versions:
            version = await service._load_agent_version(work, workspace, version_id)
            spec = verified_agent_spec(version)
            _require(
                not spec.knowledge_bindings and spec.wiki_binding is None,
                "Only embedded history is allowed",
            )
            if evidence_level == "REAL_PROVIDER":
                plan = spec.model_plan
                _require(
                    plan.primary.provider == "openai-compatible"
                    and plan.primary.model == MODEL
                    and plan.primary.max_tokens >= RESERVE
                    and not plan.fallbacks
                    and plan.retry_policy.max_attempts == 1,
                    "Published model does not match the single-attempt trial route",
                )
            models.add(digest(version.resolved_spec["model"]))
        _require(len(models) == 1, "Both arms require one frozen model configuration")
        datasets = EvaluationDatasetService()
        dataset = await datasets.create_dataset(work, context=live, name=name)
        draft = await datasets.create_version(work, context=live, dataset_id=dataset.id, items=rows)
        published = await datasets.publish_version(
            work, context=live, dataset_id=dataset.id, version_id=draft.id, strict=True
        )
        policies = EvaluationPolicyService(work)
        policy = await policies.create_draft(
            workspace_id=workspace,
            created_by=UUID(live.user_id),
            name=f"{_SOURCE}-{published.id}",
            **_SANDBOX,
        )
        policy = await policies.publish(workspace_id=workspace, version_id=policy.id)
        exp = await service.create_experiment(
            work,
            context=live,
            name=name,
            description=None,
            dataset_version_id=published.id,
            split=split,
            purpose=_PURPOSE[split],
            repetitions=REPETITIONS,
            evidence_level=evidence_level,
            budget_policy=dict(budget),
            execution_policy_version_id=policy.id,
        )
        _require(exp.build_sha == build_sha, "Worker and reviewed build differ")
        variant_ids = []
        for i, version_id in enumerate(versions):
            variant = await service.add_variant(
                work,
                context=live,
                experiment_id=exp.id,
                label=_LABELS[i],
                ordinal=i,
                agent_version_id=version_id,
                pricing_snapshot_id=pricing_snapshot_id,
                variant_metadata={**metadata, "assignment": _assignment(_LABELS[i])},
            )
            variant_ids.append(variant.id)
        frozen = await service.finalize_experiment(work, context=live, experiment_id=exp.id)
        run, exposure = await service.create_run(
            work, context=live, experiment_id=frozen.id, commit=False
        )
        _require(
            run.status == "QUEUED"
            and run.dataset_version_id == published.id
            and run.dataset_hash == content
            and run.git_commit == build_sha
            and run.execution_policy_version_id == policy.id
            and run.evidence_level == evidence_level
            and run.budget_policy == budget
            and exposure == (1 if split == "HOLDOUT" else None),
            "Queued run differs from publication",
        )
        variants = await service.verify_release_variants(
            work, context=live, run=run, variant_ids=tuple(variant_ids)
        )
        for variant, expected_id in zip(variants, versions, strict=True):
            _require(
                variant.agent_version_id == expected_id
                and variant.pricing_snapshot_id == pricing_snapshot_id
                and variant.variant_metadata.get("contracts_hash") == metadata["contracts_hash"]
                and variant.variant_metadata.get("review_hash") == review_hash,
                "Unexpected release binding",
            )
        await _audit(work, run, split, method_hash)
        return run.id


def _slot_report(run, variants, items, slots):
    plan = {(variants[v].id, items[i].id, r) for i, v, r in order_slots(len(items))}
    remaining = plan.copy()
    counts = Counter()
    for variant, item, repetition, key, status in slots:
        identity = (variant, item, repetition)
        _require(
            identity in remaining
            and key == case_execution_key(run.id, *identity)
            and status in ("PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"),
            "Invalid or duplicate execution slot",
        )
        remaining.remove(identity)
        counts[status] += 1
    _require(not remaining or (run.status == "QUEUED" and not slots), "Incomplete native plan")
    if run.status == "SUCCEEDED":
        _require(counts["SUCCEEDED"] == len(plan), "Incomplete native success")
    if run.status == "QUEUED":
        _require(counts["PENDING"] == len(slots), "Nonpending slot before dispatch")
    return dict(
        planned=len(plan),
        slots=len(slots),
        succeeded=counts["SUCCEEDED"],
        failed=counts["FAILED"],
        cancelled=counts["CANCELLED"],
        pending=counts["PENDING"],
        running=counts["RUNNING"],
    )


async def _audit(work, run, split, method_hash):
    _check_run(run, split)
    workspace = run.workspace_id
    experiment = await work.get(EvaluationExperiment, run.experiment_id)
    dataset = await work.get(EvaluationDatasetVersion, run.dataset_version_id)
    _require(
        dataset is not None
        and experiment is not None
        and dataset.workspace_id == experiment.workspace_id == workspace
        and dataset.status == "PUBLISHED"
        and experiment.status == "READY"
        and dataset.id == experiment.dataset_version_id
        and dataset.schema_version == experiment.dataset_schema_version == 1
        and dataset.content_hash == run.dataset_hash == experiment.dataset_content_hash
        and experiment.spec_hash == run.experiment_spec_hash == digest(experiment.spec_json)
        and experiment.build_sha == run.git_commit
        and experiment.split == split
        and experiment.purpose == run.purpose
        and experiment.repetitions == REPETITIONS
        and experiment.holdout_exposure_index == (1 if split == "HOLDOUT" else None)
        and experiment.spec_json["runtime"]["execution_policy"]
        == {
            "mode": "SANDBOX",
            "version_id": str(run.execution_policy_version_id),
            "policy_hash": policy_version_hash(_SANDBOX),
        },
        "Invalid frozen trial or dataset binding",
    )
    arm = EvaluationExperimentVariant
    variants = list(
        await work.scalars(
            select(arm)
            .where(arm.workspace_id == workspace, arm.experiment_id == experiment.id)
            .order_by(arm.ordinal)
        )
    )
    _require(tuple(v.label for v in variants) == _LABELS, "Expected two ordered variants")
    for variant in variants:
        _check_variant(run, variant, method_hash)
    _require(
        len({v.pricing_snapshot_id for v in variants}) == 1
        and len({v.variant_metadata["contracts_hash"] for v in variants}) == 1
        and len({v.variant_metadata.get("review_hash") for v in variants}) == 1,
        "Mixed releases",
    )
    await ExperimentService().verify_ready_bindings(work, experiment, variants=variants, run=run)
    await _verify_exposure(work, run)
    budget = EvaluationHoldoutBudget
    counters = (
        await work.execute(
            select(budget.max_exposures, budget.used_exposures).where(
                budget.workspace_id == workspace,
                budget.dataset_version_id == dataset.id,
                budget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
    ).all()
    _require(counters == ([(1, 1)] if split == "HOLDOUT" else []), "Invalid exposure budget")
    item = EvaluationDatasetItem
    items = list(
        await work.scalars(
            select(item)
            .where(item.workspace_id == workspace, item.dataset_version_id == dataset.id)
            .order_by(item.ordinal)
        )
    )
    rows = [{k: getattr(row, k) for k in _ROW} for row in items]
    _require(
        bool(items)
        and (split == "DEV" or len(items) == 80)
        and all(
            x.split == split
            and x.category == "PREFIX_REGRESSION"
            and x.ordinal == i
            and x.source_provenance["source_kind"] == _SOURCE
            for i, x in enumerate(items)
        )
        and dataset_content_hash(rows) == run.dataset_hash,
        "Persisted history differs from publication",
    )
    slot = EvaluationExperimentCaseResult
    slots = (
        await work.execute(
            select(
                slot.experiment_variant_id,
                slot.dataset_item_id,
                slot.repetition_index,
                slot.case_execution_key,
                slot.status,
            ).where(slot.workspace_id == workspace, slot.experiment_run_id == run.id)
        )
    ).all()
    return dict(
        run_id=str(run.id),
        status=str(run.status),
        dataset_hash=run.dataset_hash,
        spec_hash=run.experiment_spec_hash,
        contracts_hash=variants[0].variant_metadata["contracts_hash"],
        exposures=len(counters),
        **_slot_report(run, variants, items, slots),
    )


async def verify_run(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    *,
    run_id: UUID,
    method_hash: str,
    split: str = "DEV",
) -> dict:
    """Read committed bindings and slots without accessing observations or sidecars."""
    async with _publication(session, context) as (work, live):
        service = ExperimentService()
        run, _ = await service.get_run(work, context=live, run_id=run_id)
        _check_run(run, split)
        variants = await service.list_variants(work, context=live, experiment_id=run.experiment_id)
        _require(len(variants) == 2, "Invalid variant count")
        await service.verify_release_variants(
            work, context=live, run=run, variant_ids=tuple(v.id for v in variants)
        )
        return await _audit(work, run, split, method_hash)


async def execute(
    factory, *, run_id: UUID, driver, owner: str, settings, method_hash: str, split: str = "DEV"
) -> None:
    """Dispatch a committed QUEUED run once. Recovery requires separate reconciliation."""
    _require(
        bool(driver)
        and callable(getattr(driver, "prepare", None))
        and "case_identity" in signature(driver.prepare).parameters
        and type(owner) is str
        and bool(owner.strip()),
        "An explicit fenced case driver and owner are required",
    )
    async with factory() as work:
        run = await work.get(EvaluationExperimentRun, run_id)
        _require(run is not None and run.status == "QUEUED", "Expected a fresh queued run")
        report = await _audit(work, run, split, method_hash)
        contracts = getattr(driver, "contracts", None)
        if split == "HOLDOUT" or contracts is not None:
            _require(
                getattr(driver, "method_hash", None) == method_hash
                and digest(contracts) == report["contracts_hash"],
                "Driver differs from frozen method or wire contracts",
            )
    await ExperimentRunner(factory, driver=driver).execute(
        run_id=run_id, owner=owner, settings=settings
    )
