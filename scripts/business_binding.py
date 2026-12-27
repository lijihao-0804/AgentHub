"""One private, migrated loopback PG workspace per synthetic business HOLDOUT.

Pass create_database's session factory and a published parent identity (actor_id,
workspace_id, version_id, spec_hash). No connection discovery or model dispatch.
The caller attests database isolation, sample review, source SHA and external model
settings. The parent is a platform anchor, not evidence of the external model.

freeze(rows, **kwargs) is offline. Rows contain only id/family/domain/sha256.
method contains A/B/C definitions (or an arms dict) and common judging settings.
pricing uses CNY input_price_per_1m, output_price_per_1m and optionally
cached_input_price_per_1m as decimal strings or integers. Optional order is a
list of 240 {id, repetition_index: 0|1, order: "ABC"|...} blocks.

await bind(factory, identity, rows, **kwargs) returns schedule in execution
order. Dispatch only a fresh binding, one independent three-turn conversation
per entry. Recovery never grants permission to resend. Each native COACH
Receipt must reference the external three-turn artifact via evidence_hash.
await ingest(factory, identity, binding, receipts) accepts batches. The last
receipt closes the run. Persist await archive(factory, identity, run_id) privately.
Native check verdicts are not the business rubric or a release decision.

An explicit paired=PairedDesign(...) uses the same text collector with a distinct
protocol. Each digested item is one independent family. The balanced order,
sample count, turn count and repetitions are frozen before a single exposure.
A public subset is tagged as such; its text and labels remain external.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import permutations
from uuid import UUID, uuid4

from sqlalchemy import select

from packages.agent_runtime.models import AgentVersion
from packages.control_plane.models import Workspace
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation import external
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.datasets import (
    EvaluationDatasetService,
    dataset_content_hash,
    validate_dataset_items,
    validate_variant_metadata,
)
from packages.evaluation.datasets.families import normalized_identity, validate_family_splits
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    EvaluationHoldoutBudget,
)
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationDatasetVersion as Version,
)
from packages.evaluation.models import (
    EvaluationExperimentHoldoutExposure as Exposure,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    PricingSnapshot,
)
from packages.evaluation.reproducibility import experiment_spec_hash

_ARMS = "ABC"
_ORDERS = tuple("".join(p) for p in permutations(_ARMS))
_STUDY = "business-holdout-v1"


def _check(value, message="Business HOLDOUT binding mismatch"):
    if not value:
        raise ValueError(message)


_PAIRED = "business-paired-v1"


@dataclass(frozen=True)
class PairedDesign:
    cases: int
    repetitions: int
    turns: int
    source: str = "synthetic"

    def __post_init__(self):
        _check(all(type(n) is int for n in (self.cases, self.repetitions, self.turns)))
        _check(2 <= self.cases <= 120 and self.cases % 2 == 0)
        _check(1 <= self.repetitions <= 5 and 1 <= self.turns <= 12)
        _check(self.source in ("synthetic", "public"))


def _design(frozen):
    if frozen.get("study") == _STUDY:
        _check("paired" not in frozen and frozen["turns"] == 3)
        return None
    _check(frozen.get("study") == _PAIRED and type(frozen.get("paired")) is dict)
    spec = PairedDesign(**frozen["paired"])
    _check(frozen["paired"] == asdict(spec) and spec.turns == frozen["turns"])
    return spec


def _samples(rows, paired=None):
    count = paired.cases if paired else 120
    _check(type(rows) is list and len(rows) == count, "Wrong number of sealed cases")
    families, domains, ids, hashes = {}, {}, set(), set()
    for row in rows:
        _check(type(row) is dict and row.keys() == {"id", "family", "domain", "sha256"})
        for value in row.values():
            _check(type(value) is str and re.fullmatch(r"[\w.:-]{1,128}", value))
        _check(re.fullmatch("[a-f0-9]{64}", row["sha256"]))
        ids.add(normalized_identity(row["id"]))
        hashes.add(row["sha256"])
        family, domain = row["family"], row["domain"]
        families.setdefault(family, []).append(domain)
        domains.setdefault(domain, set()).add(family)
    _check(len(ids) == len(hashes) == count, "Duplicate sample identity or digest")
    if paired:
        _check(len(set(map(normalized_identity, families))) == count)
        _check(len(set(map(normalized_identity, domains))) == len(domains))
        return sorted(rows, key=lambda row: row["id"])
    _check(len(set(map(normalized_identity, families))) == len(families) == 60)
    _check(len(set(map(normalized_identity, domains))) == len(domains) == 6)
    _check(all(len(group) == 10 for group in domains.values()))
    _check(all(len(pair) == 2 and pair[0] == pair[1] for pair in families.values()))
    return sorted(rows, key=lambda row: row["id"])


def _order(rows, seed, order, paired=None):
    if paired:
        return _balanced_pairs(rows, seed, order, paired)
    if order is None:
        ranked = sorted(rows, key=lambda row: digest([seed, row["id"]]))
        order = [
            {"id": row["id"], "repetition_index": rep, "order": _ORDERS[(i + rep) % 6]}
            for rep in range(2)
            for i, row in enumerate(ranked)
        ]
    _check(type(order) is list and len(order) == 240)
    remaining = {(r["id"], rep) for r in rows for rep in range(2)}
    for block in order:
        _check(type(block) is dict and block.keys() == {"id", "repetition_index", "order"})
        key = block["id"], block["repetition_index"]
        _check(type(key[0]) is str and type(key[1]) is int and key in remaining)
        remaining.remove(key)
        _check(block["order"] in _ORDERS)
    _check(Counter(b["order"] for b in order) == dict.fromkeys(_ORDERS, 40))
    return order


def _balanced_pairs(rows, seed, order, paired):
    if order is None:
        ranked = sorted(rows, key=lambda row: digest([seed, row["id"]]))
        order = [
            {"id": row["id"], "repetition_index": rep, "order": ("BC", "CB")[(i + rep) % 2]}
            for rep in range(paired.repetitions)
            for i, row in enumerate(ranked)
        ]
    _check(type(order) is list and len(order) == paired.cases * paired.repetitions)
    pending = {row["id"] for row in rows}
    for rep in range(paired.repetitions):
        part = order[rep * paired.cases : (rep + 1) * paired.cases]
        for block in part:
            _check(type(block) is dict and block.keys() == {"id", "repetition_index", "order"})
            _check(type(block["repetition_index"]) is int and block["repetition_index"] == rep)
            _check(type(block["id"]) is str and block["order"] in ("BC", "CB"))
        _check({x["id"] for x in part} == pending)
        _check(sum(x["order"] == "BC" for x in part) * 2 == paired.cases)
    return order


def freeze(rows, *, build, model, pricing, method, seed, max_cost_cny, order=None, paired=None):
    """Prepare a deterministic, JSON-only commitment. No database or filesystem I/O."""
    _check(paired is None or type(paired) is PairedDesign)
    rows = _samples(rows, paired)
    _check(type(build) is str and re.fullmatch("[0-9a-f]{40}", build))
    _check(type(model) is str and model.strip() and type(seed) is int)
    _check(type(method) is dict)
    arms = method.get("arms", method)
    labels = "BC" if paired else _ARMS
    _check(type(arms) is dict and all(arms.get(k) for k in labels))
    if paired:
        _check(arms.keys() == set(labels))
    _check(
        len({digest(arms[k]) for k in labels}) == len(labels), "Expected distinct arm definitions"
    )
    required = {"input_price_per_1m", "output_price_per_1m"}
    _check(type(pricing) is dict and required <= pricing.keys())
    _check(pricing.keys() <= required | {"cached_input_price_per_1m", "currency"})
    _check(pricing.get("currency", "CNY") == "CNY")
    rates = {}
    for k in sorted(required | {"cached_input_price_per_1m"}):
        value = pricing.get(k)
        if k not in required and value is None:
            rates[k] = None
            continue
        _check(type(value) in (str, int) and re.fullmatch(r"\d{1,12}(?:\.\d{1,8})?", str(value)))
        rates[k] = str(value)
    order = _order(rows, seed, order, paired)
    frozen = dict(
        study=_STUDY,
        build=build,
        model=model,
        pricing={"currency": "CNY", **rates},
        method=method,
        seed=seed,
        max_cost_cny=max_cost_cny,
        order=order,
        samples_hash=digest(rows),
        order_hash=digest(order),
        turns=3,
    )
    if paired:
        frozen.update(study=_PAIRED, paired=asdict(paired), turns=paired.turns)
    frozen = json.loads(canonical_json(validate_variant_metadata(frozen)))
    _plan(frozen)
    return frozen


def _plan(frozen):
    key = digest(frozen)
    return external.ExternalPlan(
        request_id=UUID(hex=key[:32]),
        channel="COACH",
        client_build=frozen["build"],
        method_hash=key,
        ttl_seconds=86400,
        max_cost_cny=frozen["max_cost_cny"],
    )


def _items(rows, paired=None):
    source = paired.source if paired else "synthetic"
    study = _PAIRED if paired else _STUDY
    prefix = "external-pair:" if paired else "external-three-turn:"
    items = validate_dataset_items(
        [
            dict(
                ordinal=i,
                case_key=r["id"],
                category="KNOWLEDGE_QA",
                split="HOLDOUT",
                input={"question": prefix + r["sha256"]},
                expected={"answer": "external-rubric:" + r["sha256"], "citations": []},
                tags=[source, study],
                source_provenance=dict(
                    source_kind=source,
                    source_id=r["id"],
                    family_id=r["family"],
                    source_group_id=r["family"],
                    domain=r["domain"],
                    sha256=r["sha256"],
                ),
            )
            for i, r in enumerate(rows)
        ]
    )
    validate_family_splits(items, strict=True)
    return items


@asynccontextmanager
async def _session(factory, identity):
    engine = factory.kw["bind"]
    url = engine.url
    _check(
        url.get_backend_name() == "postgresql"
        and url.host == "127.0.0.1"
        and url.port
        and url.database not in (None, "", "postgres", "template0", "template1")
        and not url.query,
        "Explicit isolated loopback PostgreSQL required",
    )
    workspace = UUID(str(identity["workspace_id"]))
    principal = PrincipalContext(
        user_id=str(identity["actor_id"]), request_id=str(uuid4()), trace_id=str(uuid4())
    )
    async with engine.begin() as conn:
        async with factory(bind=conn, join_transaction_mode="create_savepoint") as session:
            access = await TenantService().get_workspace_access(
                session, principal=principal, workspace_id=workspace
            )
            external.require_writer(access.context)
            yield session, access.context, workspace


async def bind(factory, identity, rows, **kwargs):
    frozen = freeze(rows, **kwargs)
    paired = _design(frozen)
    items = _items(_samples(rows, paired), paired)
    async with _session(factory, identity) as (db, ctx, ws):
        # Keep this lock across the service commits (savepoints). A new method,
        # request id or relabelled dataset cannot reset the workspace allowance.
        _check(await db.scalar(select(Workspace.id).where(Workspace.id == ws).with_for_update()))
        previous = (
            await db.scalars(select(Exposure).where(Exposure.workspace_id == ws))
        ).one_or_none()
        if previous is None:
            run_id = await _publish(db, ctx, ws, identity, frozen, items)
        else:
            run_id = previous.experiment_run_id
        result = await _read(db, ctx, ws, identity, run_id)
        _check(result["method_hash"] == digest(frozen), "Workspace exposure already consumed")
        result["fresh"] = previous is None
        return result


async def _publish(db, ctx, ws, identity, frozen, items):
    agent = await db.scalar(
        select(AgentVersion).where(
            AgentVersion.workspace_id == ws, AgentVersion.id == UUID(str(identity["version_id"]))
        )
    )
    _check(agent and agent.resolved_spec_hash == identity["spec_hash"])
    parent = agent.resolved_spec["model"]
    paired = _design(frozen)
    datasets = EvaluationDatasetService()
    dataset = await datasets.create_dataset(db, context=ctx, name=frozen["study"])
    version = await datasets.create_version(db, context=ctx, dataset_id=dataset.id, items=items)
    version = await datasets.publish_version(
        db, context=ctx, dataset_id=dataset.id, version_id=version.id, strict=True
    )
    price = await datasets.create_pricing_snapshot(
        db,
        context=ctx,
        name=frozen["study"],
        provider=parent["provider"],
        model=parent["model"],
        effective_at=datetime.now(UTC),
        source_note="External CNY rates. Model in variant metadata.",
        **frozen["pricing"],
    )
    service = ExperimentService(StaticBuildIdentityProvider(frozen["build"]))
    exp = await service.create_experiment(
        db,
        context=ctx,
        name=frozen["study"],
        description="External paired text comparison"
        if paired
        else "External synthetic three-turn comparison",
        dataset_version_id=version.id,
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        repetitions=paired.repetitions if paired else 2,
        budget_policy={"holdout_max_exposures": 1},
    )
    for i, arm in enumerate("BC" if paired else _ARMS):
        await service.add_variant(
            db,
            context=ctx,
            experiment_id=exp.id,
            label=arm,
            agent_version_id=agent.id,
            pricing_snapshot_id=price.id,
            ordinal=i,
            variant_metadata={"arm": arm, "frozen": frozen},
        )
    await service.finalize_experiment(db, context=ctx, experiment_id=exp.id)
    manifest = await external.register(db, ctx, exp.id, _plan(frozen))
    _check(manifest["status"] == "RUNNING" and manifest["exposure_index"] == 1)
    return UUID(manifest["run_id"])


def _schedule(order, variants, rows, paired=None):
    by_id = {str(v.id): v for v in variants}
    slots = {}
    for row in rows:
        variant = by_id.get(str(row["variant_id"]))
        _check(variant is not None)
        key = row["case_key"], row["repetition_index"], variant.label
        _check(key not in slots)
        slots[key] = dict(
            case_key=row["case_key"],
            repetition_index=row["repetition_index"],
            arm=variant.label,
            variant_id=str(variant.id),
            agent_version_id=str(variant.agent_version_id),
            resolved_spec_hash=variant.resolved_spec_hash,
            case_execution_key=row["case_execution_key"],
        )
    expected_count = paired.cases * paired.repetitions * 2 if paired else 720
    _check(len(slots) == len({r["case_execution_key"] for r in rows}) == expected_count)
    schedule = []
    for block in order:
        for arm in block["order"]:
            key = block["id"], block["repetition_index"], arm
            _check(key in slots)
            schedule.append(slots.pop(key))
    _check(not slots)
    return schedule


async def _read(db, ctx, ws, identity, run_id):
    # Native report takes a shared run lock and verifies the trial and receipt hashes.
    report = await external.report(db, ctx, run_id)
    run = await db.get(Run, run_id)
    _check(run.workspace_id == ws and str(run.created_by) == str(identity["actor_id"]))
    _check(run.purpose == "HOLDOUT_VALIDATION" and run.split == "HOLDOUT")
    service = ExperimentService()
    exp = await service.get_experiment(db, context=ctx, experiment_id=run.experiment_id)
    variants = await service.list_variants(db, context=ctx, experiment_id=exp.id)
    _check(len(variants) in (2, 3))
    _check(exp.spec_hash == experiment_spec_hash(exp.spec_json) == run.experiment_spec_hash)
    await service.verify_ready_bindings(db, exp, variants=variants, run=run)
    frozen = variants[0].variant_metadata["frozen"]
    plan = _plan(frozen).model_dump(mode="json")
    paired = _design(frozen)
    _check(run.repetitions == (paired.repetitions if paired else 2))
    _check([v.label for v in variants] == list("BC" if paired else _ARMS))
    _check(frozen["build"] == run.git_commit == exp.build_sha)
    _check(all(run.external_execution[k] == v for k, v in plan.items()))
    for v in variants:
        _check(v.variant_metadata["arm"] == v.label and v.variant_metadata["frozen"] == frozen)
        _check(str(v.agent_version_id) == str(identity["version_id"]))
        _check(v.resolved_spec_hash == identity["spec_hash"])
        _check(v.pricing_snapshot_id == variants[0].pricing_snapshot_id)
        await service._validate_stored_variant(db, ctx, v, ws)
    price = await db.get(PricingSnapshot, variants[0].pricing_snapshot_id)
    _check(price.content_hash == variants[0].pricing_snapshot_hash)
    version = await db.get(Version, run.dataset_version_id)
    _check(version.status == "PUBLISHED" and version.id == exp.dataset_version_id)
    _check(version.schema_version == exp.dataset_schema_version)
    items = (
        await db.scalars(
            select(Item)
            .where(Item.workspace_id == ws, Item.dataset_version_id == version.id)
            .order_by(Item.ordinal)
        )
    ).all()
    samples = _samples(
        [
            dict(
                id=item.case_key,
                family=item.source_provenance["family_id"],
                domain=item.source_provenance["domain"],
                sha256=item.source_provenance["sha256"],
            )
            for item in items
        ],
        paired,
    )
    if paired:
        _balanced_pairs(samples, frozen["seed"], frozen["order"], paired)
    expected = _items(samples, paired)
    _check(
        all(
            {k: getattr(item, k) for k in fields} == fields
            for item, fields in zip(items, expected, strict=True)
        )
    )
    _check(
        dataset_content_hash(expected, schema_version=version.schema_version)
        == version.content_hash
        == run.dataset_hash
        == exp.dataset_content_hash
    )
    _check(
        digest(samples) == frozen["samples_hash"]
        and digest(frozen["order"]) == frozen["order_hash"]
    )
    exposure = (await db.scalars(select(Exposure).where(Exposure.workspace_id == ws))).one()
    budget = (
        await db.scalars(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == ws,
                EvaluationHoldoutBudget.dataset_version_id == version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
    ).one()
    _check(exposure.experiment_run_id == run.id and exposure.dataset_version_id == version.id)
    _check(exposure.experiment_id == exp.id and exposure.purpose == run.purpose)
    _check(
        exposure.exposure_index
        == budget.max_exposures
        == budget.used_exposures
        == run.external_execution["exposure_index"]
        == 1
    )
    schedule = _schedule(frozen["order"], variants, report["rows"], paired)
    return dict(
        **run.external_execution,
        run_id=str(run.id),
        status=run.status,
        workspace_id=str(ws),
        dataset_id=str(version.dataset_id),
        dataset_version_id=str(version.id),
        dataset_hash=version.content_hash,
        schema_version=version.schema_version,
        experiment_id=str(exp.id),
        experiment_hash=exp.spec_hash,
        build=run.git_commit,
        evaluator_hash=digest(exp.evaluator_manifest),
        exposure_id=str(exposure.id),
        exposed_at=exposure.created_at.isoformat(),
        budget_id=str(budget.id),
        used_exposures=budget.used_exposures,
        max_exposures=budget.max_exposures,
        pricing_snapshot_id=str(price.id),
        pricing_hash=price.content_hash,
        variants={v.label: service._variant_spec(v) for v in variants},
        frozen=frozen,
        samples=samples,
        schedule=schedule,
        planned_turns=len(schedule) * frozen["turns"],
        report=json.loads(json.dumps(report, default=str)),
    )


async def archive(factory, identity, run_id):
    """Read only. Pending and missing receipts remain explicit, even on expiry."""
    async with _session(factory, identity) as (db, ctx, ws):
        return await _read(db, ctx, ws, identity, UUID(str(run_id)))


async def ingest(factory, identity, binding, receipts):
    """No grading or inference. Native delivery verifies keys and deduplicates receipts."""
    payload = external.Delivery(
        plan_hash=binding["plan_hash"],
        client_build=binding["client_build"],
        method_hash=binding["method_hash"],
        receipts=receipts,
    )
    frozen = binding["frozen"]
    _check(digest(frozen) == payload.method_hash)
    paired = _design(frozen)
    _check(frozen["build"] == payload.client_build)
    _check(binding["workspace_id"] == str(identity["workspace_id"]))
    _check(binding["used_exposures"] == binding["max_exposures"] == 1)
    run_id = UUID(str(binding["run_id"]))
    async with _session(factory, identity) as (db, ctx, ws):
        run = await db.scalar(
            select(Run).where(Run.id == run_id, Run.workspace_id == ws).with_for_update()
        )
        _check(run and str(run.created_by) == str(identity["actor_id"]))
        _check(str(run.experiment_id) == binding["experiment_id"])
        _check(run.experiment_spec_hash == binding["experiment_hash"])
        _check(run.dataset_hash == binding["dataset_hash"])
        _check(run.external_execution["channel"] == "COACH" and run.split == "HOLDOUT")
        _check(
            run.external_execution["planned"]
            == (paired.cases * paired.repetitions * 2 if paired else 720)
        )
        _check(run.repetitions == (paired.repetitions if paired else 2))
        _check(
            all(
                str(r.agent_version_id) == str(identity["version_id"])
                and r.resolved_spec_hash == identity["spec_hash"]
                for r in payload.receipts
            )
        )
        ack = await external.deliver(db, ctx, run_id, payload)
        return {**ack, "run_id": str(run_id)}
