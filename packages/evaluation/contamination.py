"""Opt-in answer-copy exclusions for a single frozen evaluation split."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Mapping
from itertools import groupby
from operator import itemgetter
from uuid import UUID

from sqlalchemy import String, Uuid, and_, any_, bindparam, case, func, or_, select, union_all
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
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
_SEMANTIC = "semantic_exclusion"
_MAX_ANSWERS = 128
_MAX_CHARS = 8192
_MAX_MEMBERS = 1024
_MAX_CHUNKS = 2048
_MAX_TOTAL_CHARS = 1_000_000


def _policy(value: object) -> tuple[str, float]:
    if not isinstance(value, Mapping) or set(value) != {"encoder_hash", "threshold"}:
        raise ValueError
    digest, threshold = value["encoder_hash"], value["threshold"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError
    if type(threshold) not in (int, float) or not 0 < threshold <= 1:
        raise ValueError
    return digest, float(threshold)


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and len(value) <= _MAX_CHARS and bool(value.strip())


def validate_semantic_reference(source: Mapping[str, object], expected: object) -> None:
    if _SEMANTIC in source and (
        not isinstance(expected, Mapping) or not _valid_text(expected.get("answer"))
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            f"Provide a nonblank expected.answer of at most {_MAX_CHARS} characters.",
            422,
        )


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
    if _SEMANTIC in source:
        try:
            _policy(source[_SEMANTIC])
        except ValueError:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "semantic_exclusion requires a lowercase SHA-256 encoder_hash "
                "and threshold in (0, 1].",
                422,
            ) from None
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
) -> str | None:
    """Check every variant. Bind semantic coverage for rechecks after finalization."""
    source = EvaluationDatasetItem.source_provenance
    has_ids, has_hashes = source.has_key(_KEY), source.has_key(_HASHES)
    semantic = source.has_key(_SEMANTIC)
    scope = (
        EvaluationDatasetItem.workspace_id == workspace_id,
        EvaluationDatasetItem.dataset_version_id == dataset_version_id,
        EvaluationDatasetItem.split == split,
    )
    markers = select(has_ids, source[_KEY], has_hashes, source[_HASHES], semantic).where(*scope)
    values = await session.execute(
        union_all(
            markers.where(~semantic, or_(has_ids, has_hashes)),
            markers.where(semantic).limit(_MAX_ANSWERS + 1),
        )
    )
    marked = 0
    excluded: set[UUID] = set()
    hashes: set[str] = set()
    try:
        for with_ids, ids, with_hashes, digests, with_semantic in values:
            marked += int(with_semantic)
            if with_ids:
                excluded.update(_parse_ids(ids))
            if with_hashes:
                hashes.update(_parse_hashes(digests))
    except ValueError:
        raise _unverifiable() from None
    if marked > _MAX_ANSWERS:
        raise _unverifiable()
    if not excluded and not hashes and not marked:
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
    if not frozen or (marked and len(frozen) > _MAX_MEMBERS):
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
    membership = (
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
    if marked:
        revision_table = DocumentRevision
        membership = (
            membership.outerjoin(
                revision_table,
                and_(
                    revision_table.workspace_id == member.workspace_id,
                    revision_table.knowledge_base_id == member.knowledge_base_id,
                    revision_table.document_id == member.document_id,
                    revision_table.id == member.document_revision_id,
                ),
            )
            .add_columns(revision_table.id.label("verified_revision"))
            .limit(_MAX_MEMBERS + 1)
        )
    rows = (await session.execute(membership)).all()
    if marked and (len(rows) > _MAX_MEMBERS or any(not row.verified_revision for row in rows)):
        raise _unverifiable()
    owners: dict[UUID, tuple[UUID, UUID]] = {}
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
        if marked:
            for doc, revision in members:
                if owners.setdefault(revision, (kb_id, doc)) != (kb_id, doc):
                    raise _unverifiable()
        if hashes:
            revisions.update(revision for _, revision in members)
        frozen.remove(identity)
    if frozen:
        raise _unverifiable()
    if hashes and revisions:
        await _check_chunks(session, workspace_id, revisions, hashes)
    if marked:
        return await _check_semantic(session, workspace_id, owners, scope, marked)
    return None


async def _check_semantic(session, workspace_id, owners, scope, marked):
    source = EvaluationDatasetItem.source_provenance
    answer = EvaluationDatasetItem.expected["answer"]
    policy = source[_SEMANTIC]
    rows = await session.execute(
        select(
            case((func.length(policy.cast(String)) <= 512, policy)),
            case((func.length(answer.astext) <= _MAX_CHARS, answer)),
        )
        .where(*scope, source.has_key(_SEMANTIC))
        .limit(_MAX_ANSWERS + 1)
    )
    answers: list[str] = []
    policies = set()
    try:
        for config, reference in rows:
            policies.add(_policy(config))
            if not _valid_text(reference):
                raise ValueError
            answers.append(reference)
    except ValueError:
        raise _unverifiable() from None
    if len(answers) != marked or len(policies) != 1:
        raise _unverifiable()
    encoder_hash, threshold = policies.pop()

    chunk = DocumentChunk
    chunks = await session.execute(
        select(
            chunk.document_revision_id,
            chunk.knowledge_base_id,
            chunk.document_id,
            chunk.ordinal,
            chunk.normalized_content_hash,
            case((func.length(chunk.text) <= _MAX_CHARS, chunk.text)),
        )
        .where(
            chunk.workspace_id == workspace_id,
            chunk.document_revision_id == any_(bindparam("ids", list(owners), type_=ARRAY(Uuid()))),
        )
        .order_by(chunk.document_revision_id, chunk.ordinal)
        .limit(_MAX_CHUNKS + 1)
    )
    documents: dict[UUID, list[str]] = {}
    coverage = []
    total = sum(map(len, answers))
    for index, (revision, kb, doc, ordinal, digest, content) in enumerate(chunks):
        if index >= _MAX_CHUNKS or owners.get(revision) != (kb, doc) or not _valid_text(content):
            raise _unverifiable()
        document = documents.setdefault(revision, [])
        total += len(content)
        if (
            ordinal != len(document)
            or total > _MAX_TOTAL_CHARS
            or hashlib.sha256(content.encode("utf-8")).hexdigest() != digest
        ):
            raise _unverifiable()
        document.append(content)
        coverage.append([str(revision), ordinal, digest])
    if documents.keys() != owners.keys():
        raise _unverifiable()
    try:
        from packages.evaluation.semantic_match import matches

        hit = await asyncio.to_thread(
            matches,
            answers,
            list(documents.values()),
            encoder_hash=encoder_hash,
            threshold=threshold,
        )
    except Exception:
        raise _unverifiable() from None
    if type(hit) is not bool:
        raise _unverifiable()
    if hit:
        raise AgentHubError(
            "EVALUATION_KNOWLEDGE_SEMANTIC_MATCH",
            "Semantic similarity reached the frozen threshold. Review the knowledge.",
            409,
        )
    return canonical_json_hash(
        {
            "schema": "semantic-screen-v1",
            "encoder": encoder_hash,
            "threshold": threshold,
            "references": sorted(canonical_json_hash(a) for a in answers),
            "chunks": coverage,
        }
    )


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
