"""Project only admitted, run-scoped chunk digests from the answering MODEL."""

from __future__ import annotations

import re
from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.frozen import verified_agent_spec
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.reproducibility import (
    frozen_variant_projection,
    normalize_knowledge_snapshots,
    variant_hash,
)

_HASH = re.compile("[0-9a-f]{64}")
_RECEIPT = "evaluation_visible_evidence"


def _bound_run(run, variant, item, agent_run, version, input_text):
    return (
        item.category == "KNOWLEDGE_QA"
        and agent_run.status == "SUCCEEDED"
        and agent_run.failure_code is None
        and agent_run.is_evaluation is True
        and run.evidence_level in ("REAL_PROVIDER", "PRODUCTION_SAMPLE")
        and type(agent_run.final_output) is str
        and agent_run.final_output.strip()
        and isinstance(input_text, str)
        and input_text.strip()
        and agent_run.input_text == input_text
        and all(
            isinstance(v, UUID)
            for v in (
                run.id,
                run.workspace_id,
                run.created_by,
                run.experiment_id,
                run.dataset_version_id,
                variant.id,
                item.id,
                agent_run.id,
                version.id,
            )
        )
        and run.workspace_id
        == variant.workspace_id
        == item.workspace_id
        == agent_run.workspace_id
        == version.workspace_id
        and run.experiment_id == variant.experiment_id
        and run.created_by == agent_run.created_by
        and run.dataset_version_id == item.dataset_version_id
        and run.split == item.split
        and run.split in ("DEV", "HOLDOUT")
        and agent_run.agent_version_id == variant.agent_version_id == version.id
        and agent_run.resolved_spec_hash == variant.resolved_spec_hash == version.resolved_spec_hash
        and agent_run.effective_wiki_publications == variant.effective_wiki_publications
        and variant_hash(**frozen_variant_projection(variant)) == variant.variant_hash
    )


def _bindings(variant, agent_run, spec):
    from packages.agent_runtime.evaluation_evidence import binding_key

    frozen = normalize_knowledge_snapshots(variant.effective_knowledge_snapshots)
    actual = agent_run.effective_knowledge_snapshots
    if not frozen or len(frozen) != len(spec.knowledge_bindings) or type(actual) is not list:
        return None
    # Schema v1 published pins without KB ids. Match them by snapshot, never by
    # their pre-normalization position. LATEST uses only the experiment's freeze.
    legacy = all(b.knowledge_base_id is None for b in spec.knowledge_bindings)
    published = {
        b.snapshot_id if legacy else b.knowledge_base_id: b for b in spec.knowledge_bindings
    }
    allowed, bases, snapshots = set(), set(), set()
    for entry, observed in zip(frozen, actual, strict=True):
        kb = UUID(entry["knowledge_base_id"])
        snapshot = UUID(entry["snapshot_id"])
        digest = entry["snapshot_content_hash"]
        binding = published.pop(snapshot if legacy else kb)
        if (
            kb in bases
            or snapshot in snapshots
            or not _HASH.fullmatch(digest)
            or entry["knowledge_base_id"] != str(kb)
            or entry["snapshot_id"] != str(snapshot)
            or binding.binding_mode != entry["binding_mode"]
            or (
                binding.binding_mode == "PINNED"
                and (binding.snapshot_id != snapshot or binding.snapshot_hash != digest)
            )
            or observed
            != {
                "knowledge_base_id": str(kb),
                "snapshot_id": str(snapshot),
                "snapshot_hash": digest,
            }
        ):
            return None
        bases.add(kb)
        snapshots.add(snapshot)
        allowed.add(binding_key(agent_run.workspace_id, agent_run.id, kb, snapshot))
    return allowed


def _answer_receipt(steps, agent_run, spec):
    from packages.agent_runtime.evaluation_evidence import validated_receipt

    # The query is sequence-ordered. Never search backwards for a usable receipt.
    previous = rounds = 0
    for step in steps:
        if (
            type(step.sequence_number) is not int
            or step.sequence_number <= previous
            or step.workspace_id != agent_run.workspace_id
            or step.agent_run_id != agent_run.id
            or step.kind not in ("MODEL", "AUXILIARY_MODEL")
        ):
            return None
        previous = step.sequence_number
        if step.kind == "MODEL":
            rounds += 1
            if (
                type(step.safe_metadata.get("model_round")) is not int
                or step.safe_metadata["model_round"] != rounds
            ):
                return None
    last = steps[-1]
    meta = last.safe_metadata
    if (
        last.kind != "MODEL"
        or last.status != "SUCCEEDED"
        or type(agent_run.model_step_count) is not int
        or agent_run.model_step_count != rounds
        or type(meta["tool_count"]) is not int
        or meta["tool_count"] != 0
        or meta["usage_source"] != "generation"
        or meta.get("attempt_status", "SUCCEEDED") != "SUCCEEDED"
        or meta.get("actor_role", "AGENT") != "AGENT"
        or (
            "inference_origin" in meta
            and meta["inference_origin"] not in ("REAL_REMOTE", "REAL_LOCAL")
        )
        or meta.get("error_code") is not None
        or "model_purpose" in meta
        or "paper_sentence_selection_scheduled" in meta
        or meta["provider"].strip().lower() in {"", "fake", "mock", "scripted", "deterministic"}
        or not any(
            (p.provider, p.model) == (meta["provider"], meta["model"])
            for p in spec.model_plan.chain
        )
    ):
        return None
    return validated_receipt(meta.get(_RECEIPT))


async def visible_chunk_digests(
    session, *, run, variant, item, agent_run, version, steps, input_text
):
    """None means no proof. Only a valid, explicitly empty receipt returns []."""
    try:
        if not steps or not _bound_run(run, variant, item, agent_run, version, input_text):
            return None
        spec = verified_agent_spec(version)
        receipt = _answer_receipt(steps, agent_run, spec)
        if receipt is None:
            return None
        allowed = _bindings(variant, agent_run, spec)
        if not allowed:
            return None
        seen = {}
        revisions = {}
        for entry in receipt["items"]:
            identity = (entry["binding"], entry["revision"])
            if (
                entry["binding"] not in allowed
                or revisions.setdefault(entry["revision"], entry["binding"]) != entry["binding"]
                or seen.setdefault(entry["chunk"], identity) != identity
            ):
                return None
        # The producer domain-separates these three purposes. A repeated digest
        # across roles cannot be disambiguated by the consumer.
        if allowed & seen.keys() or (allowed | seen.keys()) & revisions.keys():
            return None
    except (AgentHubError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None

    # The runner links the prepared Run before dispatch. Check uniqueness before
    # comparing the case, so a second, conflicting link cannot be filtered away.
    case = EvaluationExperimentCaseResult
    links = (
        await session.execute(
            select(case.experiment_run_id, case.experiment_variant_id, case.dataset_item_id)
            .where(case.workspace_id == run.workspace_id, case.agent_run_id == agent_run.id)
            .limit(2)
        )
    ).all()
    if links != [(run.id, variant.id, item.id)]:
        return None
    return list(seen)
