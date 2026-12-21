"""Opt-in answer-copy exclusions for a single frozen evaluation split."""

from __future__ import annotations

import re
from collections.abc import Mapping
from itertools import groupby
from operator import itemgetter
from uuid import UUID

from sqlalchemy import String, Uuid, and_, any_, bindparam, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import EvaluationDatasetItem, EvaluationExperimentVariant
from packages.evaluation.reproducibility import normalize_knowledge_snapshots
from packages.knowledge.models import (
    DocumentChunk,
    DocumentRevision,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)
from packages.knowledge.snapshots import KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION, _content_hash

_KEY = "excluded_document_revision_ids"
_HASHES = "excluded_chunk_hashes"
_MAX_PER_ITEM = 64


def _parse_ids(values: object) -> set[UUID]:
    if not isinstance(values, list) or not 1 <= len(values) <= _MAX_PER_ITEM:
        raise ValueError
    ids: set[UUID] = set()
    for value in values:
        if not isinstance(value, str) or len(value) != 36:
            raise ValueError
        revision = UUID(value)
        if str(revision) != value or revision in ids:
            raise ValueError
        ids.add(revision)
    return ids


def _parse_hashes(values: object) -> set[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= _MAX_PER_ITEM:
        raise ValueError
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in values
    ):
        raise ValueError
    if len(set(values)) != len(values):
        raise ValueError
    return set(values)


def validate_exclusions(source: Mapping[str, object]) -> None:
    for key, parse, kind in (
        (_KEY, _parse_ids, "canonical UUIDs"),
        (_HASHES, _parse_hashes, "lowercase SHA-256 digests"),
    ):
        if key not in source:
            continue
        try:
            parse(source[key])
        except ValueError:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                f"{key} must contain 1 to {_MAX_PER_ITEM} unique {kind}.",
                422,
            ) from None


def _unverifiable() -> AgentHubError:
    return AgentHubError(
        "EVALUATION_KNOWLEDGE_UNVERIFIABLE",
        "Cannot verify the frozen knowledge against dataset exclusions.",
        409,
    )


async def assert_clean_knowledge(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    dataset_version_id: UUID,
    split: str,
    variants: list[EvaluationExperimentVariant],
) -> None:
    """Check the union of this split's exclusions against every frozen variant."""
    source = EvaluationDatasetItem.source_provenance
    has_ids, has_hashes = source.has_key(_KEY), source.has_key(_HASHES)
    values = await session.execute(
        select(has_ids, source[_KEY], has_hashes, source[_HASHES]).where(
            EvaluationDatasetItem.workspace_id == workspace_id,
            EvaluationDatasetItem.dataset_version_id == dataset_version_id,
            EvaluationDatasetItem.split == split,
            or_(has_ids, has_hashes),
        )
    )
    excluded: set[UUID] = set()
    hashes: set[str] = set()
    try:
        for with_ids, ids, with_hashes, digests in values:
            if with_ids:
                excluded.update(_parse_ids(ids))
            if with_hashes:
                hashes.update(_parse_hashes(digests))
    except ValueError:
        raise _unverifiable() from None
    if not excluded and not hashes:
        return

    frozen: set[tuple[UUID, UUID, str]] = set()
    for variant in variants:
        if variant.workspace_id != workspace_id or not variant.effective_knowledge_snapshots:
            raise _unverifiable()
        try:
            for entry in normalize_knowledge_snapshots(variant.effective_knowledge_snapshots):
                frozen.add(
                    (
                        UUID(entry["snapshot_id"]),
                        UUID(entry["knowledge_base_id"]),
                        entry["snapshot_content_hash"],
                    )
                )
        except (AgentHubError, ValueError, TypeError):
            raise _unverifiable() from None
    if not frozen:
        raise _unverifiable()

    # One array parameter even when many cases contribute distinct exclusions.
    if excluded:
        known = await session.scalar(
            select(func.count(DocumentRevision.id)).where(
                DocumentRevision.workspace_id == workspace_id,
                DocumentRevision.id == any_(bindparam("ids", list(excluded), type_=ARRAY(Uuid()))),
            )
        )
        if known != len(excluded):
            raise _unverifiable()

    revisions: set[UUID] = set()
    snapshot, member = KnowledgeSnapshot, KnowledgeSnapshotItem
    rows = await session.execute(
        select(
            snapshot.id,
            snapshot.knowledge_base_id,
            snapshot.content_hash,
            snapshot.snapshot_schema_version,
            member.document_id,
            member.document_revision_id,
        )
        .outerjoin(
            member,
            and_(
                member.workspace_id == snapshot.workspace_id,
                member.knowledge_base_id == snapshot.knowledge_base_id,
                member.snapshot_id == snapshot.id,
            ),
        )
        .where(
            snapshot.workspace_id == workspace_id,
            snapshot.id.in_({key[0] for key in frozen}),
        )
        .order_by(snapshot.id, member.document_id, member.document_revision_id)
    )
    # A missing member could hide an answer copy. Verify the canonical membership
    # even for an empty snapshot, which has its own valid content hash.
    for key, group in groupby(rows, itemgetter(0, 1, 2, 3)):
        snapshot_id, kb_id, digest, schema = key
        identity = (snapshot_id, kb_id, digest)
        if identity not in frozen or schema != KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION:
            raise _unverifiable()
        members = [(row.document_id, row.document_revision_id) for row in group if row.document_id]
        if _content_hash(kb_id, members, schema_version=schema) != digest:
            raise _unverifiable()
        if any(revision in excluded for _, revision in members):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_CONTAMINATED",
                "Frozen knowledge contains an excluded document revision.",
                409,
            )
        if hashes:
            revisions.update(revision for _, revision in members)
        frozen.remove(identity)
    if frozen:
        raise _unverifiable()
    if hashes and revisions:
        await _check_chunks(session, workspace_id, revisions, hashes)


async def _check_chunks(session, workspace_id, revisions, hashes):
    """Match across revision IDs without fetching any chunk text or hit identities."""
    chunk = DocumentChunk
    digest = chunk.normalized_content_hash
    known, valid, hit = (
        await session.execute(
            select(
                func.count(func.distinct(chunk.document_revision_id)),
                func.bool_and(digest.op("~")("^[0-9a-f]{64}$")),
                func.bool_or(
                    digest == any_(bindparam("digests", list(hashes), type_=ARRAY(String())))
                ),
            ).where(
                chunk.workspace_id == workspace_id,
                chunk.document_revision_id
                == any_(bindparam("revisions", list(revisions), type_=ARRAY(Uuid()))),
            )
        )
    ).one()
    if hit:
        raise AgentHubError(
            "EVALUATION_KNOWLEDGE_CONTAMINATED",
            "Frozen knowledge contains an excluded chunk.",
            409,
        )
    if known != len(revisions) or not valid:
        raise _unverifiable()
