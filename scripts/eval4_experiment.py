"""Bind one local Experiment B. Caller owns the transaction and dispatch.

After commit, use ExperimentRunner(factory, driver=runtime_driver).execute(...)
with a real CaseExecutionDriver, or the worker's _execute_experiment_run.
Never use the default deterministic fixture for measuring answers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import fields
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import WorkspaceSession, bind_workspace_session, workspace_scope
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_evidence_profile_config,
    parse_closed_gold,
)
from packages.evaluation.cross_domain import CLOSED_EVIDENCE_DOMAINS, EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationDatasetItem
from packages.evaluation.scoring.registry import profile_config_hash
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.contracts import ModelCapabilities, ModelRequest, ProviderEgress
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.models import ModelProfile
from packages.model_gateway.provider_policy import resolve_options
from packages.model_gateway.repositories import ProviderRoute

_SOURCE = "eval4-experiment-b"
_GRANTS = {"evaluation_manage", "evaluation_run"}
# Native _model_snapshot fields. Profile IDs may differ between the two arms.
_STABLE_MODEL_FIELDS = {
    "profile_id",
    "credential_ref",
    "provider",
    "provider_egress",
    "model",
    "temperature",
    "max_tokens",
    "timeout_seconds",
    "capabilities",
    "retry_policy",
    "fallback_chain",
    "fallback_profiles",
}


def _stable_route(model: Mapping) -> str:
    """Resolve the published native text route offline. No profile or secret lookup."""
    if not isinstance(model, Mapping) or set(model) - _STABLE_MODEL_FIELDS:
        raise ValueError
    caps = model["capabilities"]
    # The gateway ignores unknown capability keys. An undeclared effort override
    # or retry extension must not silently become part of this comparison.
    if (
        not isinstance(caps, Mapping)
        or set(caps) - {field.name for field in fields(ModelCapabilities)}
        or model["retry_policy"] != {"max_attempts": 1}
        or not isinstance(model["provider"], str)
        or model["provider"].strip().lower().replace("_", "-") != "openai-compatible"
    ):
        raise ValueError
    declared = capabilities_from_mapping(caps)
    metadata = declared.context_metadata
    if metadata is not None and metadata.resolved_model != model["model"]:
        raise ValueError
    egress = ProviderEgress(**model["provider_egress"])
    route = ProviderRoute("openai-compatible", egress.base_url)
    profile = ModelProfile(model=model["model"], max_tokens=model["max_tokens"], capabilities=caps)
    # The native policy binds the exact Beijing endpoint, path and model snapshot.
    # Even a request preserving high effort after compaction must resolve to fixed low.
    for preserve in (False, True):
        request = ModelRequest(messages=(), preserve_high_effort=preserve)
        options = resolve_options(profile, route, request, stream=False)
        if options != {"enable_thinking": True, "reasoning_effort": "low"}:
            raise ValueError
    return canonical_json_hash(
        {
            "endpoint": egress.base_url,
            "deployment": metadata.deployment_id if metadata else None,
        }
    )


def _check_reviewed_version(label: str, spec: Mapping, method: str | None = None) -> str | None:
    """Check the method against a workspace-verified, published runtime snapshot."""
    from scripts.eval4_runtime import REVIEWED, STABILITY_METHODS, method_config

    config = method_config(REVIEWED if method is None else method)
    binding = None
    if method in STABILITY_METHODS:
        try:
            binding = _stable_route(spec["model"])
        except (KeyError, TypeError, ValueError, ModelGatewayError):
            raise ValueError(f"Reviewed {label} AgentVersion does not match the method.") from None
    model = spec["model"]
    caps = model["capabilities"]
    mode = config["modes"][label]
    attempts = model.get("retry_policy", {}).get("max_attempts")
    runtime = spec.get("runtime", {})
    if (
        spec["prompt"].get("system_prompt") != config["prompts"][label]
        or model.get("model") != config["model"]
        or caps.get("reasoning_mode") != mode
        or mode not in caps.get("reasoning_modes", ())
        or type(model.get("max_tokens")) is not int
        or model["max_tokens"] != config["max_tokens"]
        or model.get("temperature") != float(config["temperature"])
        or type(attempts) is not int
        or attempts != config["retry_attempts"]
        or (
            method in STABILITY_METHODS
            and (
                model.get("timeout_seconds") != config["provider_timeout_seconds"]
                or caps.get("gateway_adapter") != config["adapter"]
                or caps.get("max_context_tokens") != config["max_context_tokens"]
                or caps.get("max_output_tokens") != config["max_tokens"]
                or caps.get("streaming") is not False
                or caps.get("explicit_prompt_cache") is not False
            )
        )
        or model.get("fallback_chain") != []
        or model.get("fallback_profiles") != []
        or spec.get("tools") != []
        or spec.get("retrieval", {}).get("knowledge_bindings")
        or spec.get("wiki_binding")
        or runtime.get("working_state_enabled")
        or runtime.get("tool_output_offload")
        or runtime.get("subagents")
        or runtime.get("research_subagents")
        or runtime.get("memory", {}).get("thread_history_search")
    ):
        raise ValueError(f"Reviewed {label} AgentVersion does not match the method.")
    return binding


def _items(
    cases: Sequence[Mapping[str, str]], split: str, *, method_hash: str | None = None
) -> list[dict]:
    items = []
    families, prompts = set(), set()
    fields = {"id", "domain", "split", "prompt", "answer"}
    reviewed = any("reviewed_split" in row for row in cases)
    domains = CLOSED_EVIDENCE_DOMAINS
    if reviewed:
        from scripts.eval4_runtime import REVIEWED, REVIEWED_METHODS, STABILITY_METHODS

        version = cases[0].get("reviewed_version", REVIEWED)
        if version not in REVIEWED_METHODS:
            raise ValueError("Reviewed version not supported")
        if version in STABILITY_METHODS:
            domains = EXPANDED_EVIDENCE_DOMAINS
    for ordinal, row in enumerate(cases):
        if reviewed:
            row = dict(row)
            digest = row.pop("reviewed_manifest", None)
            if (
                not method_hash
                or digest
                != canonical_json_hash(
                    {"row": row, "version": version, "ordinal": ordinal, "size": len(cases)}
                )
                or row.pop("reviewed_version", REVIEWED) != version
                or row.pop("reviewed_split", None) != split
                or row.pop("reviewed_method", None) != method_hash
                or row.get("strategy") != CLOSED_EVIDENCE_V1
            ):
                raise ValueError("Reviewed plan or split changed")
        if not fields <= set(row) <= fields | {"family_id", "strategy"} or not all(
            isinstance(v, str) and v.strip() for v in row.values()
        ):
            raise ValueError("Invalid Experiment B case fields.")
        if row["split"] not in ("core", "transfer"):
            raise ValueError("Expected core or transfer.")
        family_id = row.get("family_id", row["id"])
        family = normalized_identity(family_id)
        prompt = normalized_identity(row["prompt"])
        if family in families or prompt in prompts:
            raise ValueError("Repeated family or prompt.")
        families.add(family)
        prompts.add(prompt)
        try:
            valid = canonical_json(json.loads(row["answer"])) == row["answer"]
        except (ValueError, RecursionError):
            valid = False
        if not valid:
            raise ValueError("Expected a single canonical JSON answer.")
        strategy = row.get("strategy", "EXACT_MATCH")
        if strategy == CLOSED_EVIDENCE_V1:
            if row["domain"] not in domains:
                raise ValueError("Unknown closed evidence domain")
            if split == "HOLDOUT" and not reviewed:
                raise ValueError("Reviewed manifest required for a closed holdout")
            parse_closed_gold(row["answer"])
        elif strategy != "EXACT_MATCH":
            raise ValueError("Unsupported task strategy.")
        items.append(
            {
                "ordinal": ordinal,
                "case_key": row["id"],
                "split": split,
                "category": "KNOWLEDGE_QA",
                "input": {"question": row["prompt"]},
                "expected": {
                    "answer": row["answer"],
                    "citations": [],
                    "scoring_strategy": strategy,
                },
                "tags": [row["domain"], row["split"]],
                "source_provenance": {
                    "source_kind": _SOURCE,
                    "source_id": row["id"],
                    "family_id": family_id,
                    "source_group_id": family_id,
                    "family_hash": canonical_json_hash(family),
                    "prompt_hash": canonical_json_hash(prompt),
                    "domain": row["domain"],
                    "split": row["split"],
                },
            }
        )
    if not items:
        raise ValueError("Expected a nonempty paper.")
    if len({item["expected"]["scoring_strategy"] for item in items}) != 1:
        raise ValueError("An experiment cannot mix closed evidence and exact matching.")
    return items


async def _publish_closed_profile(
    work: AsyncSession, context: WorkspaceExecutionContext, dataset_version_id: UUID
) -> tuple[UUID, str]:
    """Publish inside the paper's savepoint, using the revalidated workspace principal."""
    if not context.user_id:
        raise AgentHubError("FORBIDDEN", "A user is required to publish a profile.", 403)
    workspace_id = UUID(context.workspace_id)
    profiles = EvaluationProfileService(work)
    config = closed_evidence_profile_config()
    digest = profile_config_hash(config)
    draft = await profiles.create_draft(
        workspace_id=workspace_id,
        created_by=UUID(context.user_id),
        name=f"{_SOURCE}-{CLOSED_EVIDENCE_V1}-{dataset_version_id}",
        task_kind="KNOWLEDGE_QA",
        config=config,
    )
    published = await profiles.publish(workspace_id=workspace_id, version_id=draft.id)
    if (
        published.id != draft.id
        or published.status != "PUBLISHED"
        or published.profile_hash != digest
    ):
        raise ValueError("Closed evidence profile publication mismatch.")
    return published.id, digest


async def _check_overlap(work, workspace_id, items, split):
    # V3 budgets are per DatasetVersion. Prevent republishing the same families
    # under a new version or changing their split. DEV-only reruns are allowed.
    item = EvaluationDatasetItem
    source = item.source_provenance
    keys = [row["source_provenance"] for row in items]
    query = select(item.id).where(
        item.workspace_id == workspace_id,
        source["source_kind"].astext == _SOURCE,
        or_(
            source["family_hash"].astext.in_([k["family_hash"] for k in keys]),
            source["prompt_hash"].astext.in_([k["prompt_hash"] for k in keys]),
        ),
    )
    if split == "DEV":
        query = query.where(item.split == "HOLDOUT")
    if await work.scalar(query.limit(1)) is not None:
        raise AgentHubError("EVAL4_PAPER_OVERLAP", "Experiment B paper overlap.", 409)


async def create_run(
    db: AsyncSession,
    context: WorkspaceExecutionContext,
    cases: Sequence[Mapping[str, str]],
    *,
    baseline_version_id: UUID,
    candidate_version_id: UUID,
    pricing_snapshot_id: UUID,
    split: Literal["DEV", "HOLDOUT"],
    method_hash: str,
    candidate_pricing_snapshot_id: UUID | None = None,
    build_sha: str | None = None,
    evidence_level: Literal["CONTROLLED_SIMULATION", "REAL_PROVIDER"] = "CONTROLLED_SIMULATION",
) -> UUID:
    """Queue two published versions x three repetitions. Never commit db.

    method_hash is the SHA-256 of the caller's frozen method manifest.
    build_sha, if provided, must match the build resolved by V3.
    """
    if split not in ("DEV", "HOLDOUT") or baseline_version_id == candidate_version_id:
        raise ValueError("Expected DEV or HOLDOUT and two distinct versions.")
    if evidence_level not in ("CONTROLLED_SIMULATION", "REAL_PROVIDER"):
        raise ValueError("Unsupported Experiment B evidence level.")
    if not re.fullmatch("[0-9a-f]{64}", method_hash):
        raise ValueError("Expected a lowercase SHA-256 method digest.")
    if not _GRANTS.issubset(context.permissions):
        raise AgentHubError("FORBIDDEN", "Experiment management and execution required.", 403)
    items = _items(cases, split, method_hash=method_hash)
    reviewed = any("reviewed_split" in row for row in cases)
    workspace_id = UUID(context.workspace_id)
    with workspace_scope(context):
        if isinstance(db.sync_session, WorkspaceSession):
            await bind_workspace_session(db)
        await db.flush()
        conn = await db.connection()
        if (
            conn.dialect.name != "postgresql"
            or await conn.get_isolation_level() != "READ COMMITTED"
        ):
            raise ValueError("PostgreSQL READ COMMITTED is required.")
        # Service commits release only their own savepoints. A late failure
        # rolls back the whole paper, even if the caller catches it and commits.
        async with (
            conn.begin_nested(),
            AsyncSession(
                bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
            ) as work,
        ):
            access = await TenantService().get_workspace_access(
                work, principal=context.organization.principal, workspace_id=workspace_id
            )
            if (
                access.context.organization.organization_id != context.organization.organization_id
                or not _GRANTS.issubset(access.context.permissions)
            ):
                raise AgentHubError("FORBIDDEN", "Workspace access required.", 403)
            context = access.context.model_copy(
                update={"permissions": access.context.permissions & context.permissions}
            )
            await work.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"{_SOURCE}:{workspace_id}"},
            )
            await _check_overlap(work, workspace_id, items, split)
            service = ExperimentService()
            arms = (
                ("baseline", baseline_version_id, pricing_snapshot_id),
                (
                    "candidate",
                    candidate_version_id,
                    candidate_pricing_snapshot_id or pricing_snapshot_id,
                ),
            )
            if reviewed:
                # Reuse add_variant's integrity checks before publishing any dataset.
                version = cases[0].get("reviewed_version")
                if version is not None and candidate_pricing_snapshot_id not in (
                    None,
                    pricing_snapshot_id,
                ):
                    raise ValueError("Efficiency comparison requires identical pricing")
                routes = set()
                for label, agent_id, _ in arms:
                    agent = await service._load_agent_version(work, workspace_id, agent_id)
                    routes.add(_check_reviewed_version(label, agent.resolved_spec, version))
                if len(routes) != 1:
                    raise ValueError("Reviewed variants must use the same frozen model route.")
            datasets = EvaluationDatasetService()
            name = f"{_SOURCE}-{split}-{canonical_json_hash(items)}"
            dataset = await datasets.create_dataset(work, context=context, name=name)
            version = await datasets.create_version(
                work, context=context, dataset_id=dataset.id, items=items
            )
            await datasets.publish_version(
                work, context=context, dataset_id=dataset.id, version_id=version.id, strict=True
            )
            profile = None
            if items[0]["expected"]["scoring_strategy"] == CLOSED_EVIDENCE_V1:
                profile = await _publish_closed_profile(work, context, version.id)
            formal = split == "HOLDOUT"
            budget = {"max_concurrency": 4, "case_timeout_seconds": 120}
            if formal:
                budget["holdout_max_exposures"] = 1
            if reviewed:
                from scripts.eval4_runtime import STABILITY_METHODS, stability_budget

                if cases[0].get("reviewed_version") in STABILITY_METHODS:
                    budget = stability_budget(development=not formal)
            experiment = await service.create_experiment(
                work,
                context=context,
                name=name,
                description=None,
                dataset_version_id=version.id,
                split=split,
                repetitions=3,
                purpose="HOLDOUT_VALIDATION" if formal else "DEVELOPMENT",
                budget_policy=budget,
                evidence_level=evidence_level,
                **({"profile_version_id": profile[0]} if profile else {}),
            )
            if build_sha is not None and experiment.build_sha != build_sha:
                raise ValueError("V3 build identity mismatch.")
            for ordinal, (label, agent_id, price_id) in enumerate(arms):
                await service.add_variant(
                    work,
                    context=context,
                    experiment_id=experiment.id,
                    ordinal=ordinal,
                    label=label,
                    agent_version_id=agent_id,
                    pricing_snapshot_id=price_id,
                    variant_metadata={"method_hash": method_hash},
                )
            frozen = await service.finalize_experiment(
                work, context=context, experiment_id=experiment.id
            )
            if frozen.spec_json["runtime"]["execution_policy"]["mode"] != "READ_ONLY":
                raise ValueError("Experiment B requires a read-only policy.")
            if profile:
                binding = frozen.spec_json["runtime"].get("profile")
                if (
                    not isinstance(binding, Mapping)
                    or binding.get("version_id") != str(profile[0])
                    or binding.get("profile_hash") != profile[1]
                ):
                    raise ValueError("Frozen Experiment B profile mismatch.")
            run, exposure = await service.create_run(
                work, context=context, experiment_id=frozen.id, commit=False
            )
            if profile and run.profile_version_id != profile[0]:
                raise ValueError("Experiment B run profile mismatch.")
            if exposure != (1 if formal else None):
                raise ValueError("Unexpected exposure index.")
            await work.commit()
            return run.id
