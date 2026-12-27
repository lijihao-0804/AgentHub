"""Reading and writing long-term memory.

Selection combines lexical or semantic relevance with salience and
last-used-at decay over an agent's active rows. There is no embedding index
here and there is no plan for one until the row count makes scanning expensive,
because an unexplainable recall is worse than a slow one -- see
``docs/adr/ADR-011-memory-must-be-snapshotted.md``.

Writing is where the care is. Everything in this module's write path treats the
incoming statement as untrusted text produced by a model: it is length-checked,
kind-checked, hashed, deduplicated, and capped per turn before it is allowed to
become something a future run will read.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from math import isfinite, pow
from statistics import median
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.memory_governance import ScopedMemoryRecord, filter_active_memories
from packages.core.semantic_scoring import SemanticTextScorer, TextEmbedder
from packages.core.text import search_terms
from packages.memory.admission import restricted_source, sensitive_memory_text
from packages.memory.contracts import (
    MAX_EVIDENCE_LENGTH,
    MAX_MEMORIES_PER_TURN,
    MAX_MEMORY_LENGTH,
    MIN_MEMORY_LENGTH,
    MemoryCandidate,
    MemorySnapshotIntegrityError,
    SelectedMemory,
    memory_content_hash,
)
from packages.memory.models import (
    MEMORY_KINDS,
    MemoryContribution,
    MemoryExtractionJob,
    WorkspaceMemory,
)

ACTIVE = "ACTIVE"
SUPERSEDED = "SUPERSEDED"
INVALIDATED = "INVALIDATED"

# Ranking weights. A term hit is worth more than a reinforcement, because a
# memory that is about the current question beats a memory that is merely
# popular. Both relevance and salience are reduced by the last-used-at decay.
_TERM_WEIGHT = 100
_SEMANTIC_WEIGHT = 150.0
_SEMANTIC_MIN_SCORE = 0.25
_CONFLICT_CHECK_KINDS = frozenset({"PREFERENCE", "DECISION", "CONSTRAINT"})
_SEMANTIC_CONFLICT_THRESHOLD = 0.78
MAX_CONFLICT_CANDIDATES = 10
MAX_ACTIVE_MEMORIES_PER_OWNER = 100
MEMORY_DECAY_HALF_LIFE_DAYS = 30.0
MEMORY_ARCHIVE_AFTER_DAYS = 180
MEMORY_ARCHIVE_MAX_SALIENCE = 1
_SALIENCE_WEIGHT = 1.0
_REPLACEMENT_CUE_RE = re.compile(
    r"(?:改用|改为|换成|不再|不要再|替代|改为使用|instead\s+of|no\s+longer|"
    r"switch(?:ed)?\s+to|chang(?:ed?|ing)\s+to|replac(?:e|ing)|prefer\s+\S+\s+over)",
    re.IGNORECASE,
)


def content_hash(content: str) -> str:
    """Identity of a statement, insensitive to whitespace and letter case.

    Two extractions of the same fact rarely agree on punctuation. Hashing the
    normalized form is what turns "the team prefers short answers" arriving
    twice into one row with salience 2 rather than two rows that will both be
    injected and waste the budget saying the same thing.
    """

    return memory_content_hash(content)


def _partition(owner: UUID | None, include_shared_constraints: bool):
    own = WorkspaceMemory.owner_user_id == owner
    if owner is None or not include_shared_constraints:
        return own
    return or_(
        own, and_(WorkspaceMemory.owner_user_id.is_(None), WorkspaceMemory.kind == "CONSTRAINT")
    )


async def _lock_partition(
    session: AsyncSession,
    workspace_id: UUID,
    agent_id: UUID,
    owner_user_id: UUID | None,
    *,
    nowait: bool = False,
) -> bool:
    """Serialize decisions over the active set, including absent rows, until commit."""
    if isinstance(session, AsyncSession) and session.get_bind().dialect.name == "postgresql":
        params = {"key": f"memory-partition:{workspace_id}:{agent_id}:{owner_user_id}"}
        if nowait:
            return bool(
                await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), params
                )
            )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), params
        )
    return True


def _snapshot_hash(row: WorkspaceMemory, *, mixed: bool, legacy: bool = False) -> str:
    if not (
        getattr(row, "condition", None)
        or getattr(row, "scope_tags", None)
        or (mixed and row.owner_user_id is None)
    ):
        # The old dedup key folds case and whitespace. New snapshots bind
        # the exact rendered statement without changing row identity.
        if legacy:
            return row.content_hash
        plain = [
            "memory_plain_v2",
            row.kind,
            row.content,
            getattr(row, "owner_user_id", None) is None,
        ]
        return hashlib.sha256(json.dumps(plain, separators=(",", ":")).encode()).hexdigest()
    expiry = _utc_datetime(getattr(row, "expires_at", None))
    payload = [
        "memory_note_v1",
        row.content_hash,
        row.kind,
        row.content,
        row.condition,
        row.scope_tags,
        expiry.isoformat() if expiry else None,
        row.owner_user_id is None,
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _projects(tags: tuple[str, ...]) -> set[str]:
    # Recognize spaced/full-width markers without merging distinct project names.
    normalized = {tag.strip().lower() for tag in tags}
    return {
        tag
        for tag in normalized
        if re.match(r"project\s*[:_-]", unicodedata.normalize("NFKC", tag))
    }


def _safe_for_projection(row: WorkspaceMemory) -> bool:
    """Check every text field that can reach a note, including legacy scope metadata."""
    condition = getattr(row, "condition", None)
    tags = getattr(row, "scope_tags", None)
    if tags is not None and not isinstance(tags, (tuple, list)):
        return False
    fields = [row.content, *(tags or ())]
    if condition is not None:
        fields.append(condition)
    return row.kind in MEMORY_KINDS and all(
        isinstance(value, str) and value.strip() and not sensitive_memory_text(value)
        for value in fields
    )


def _selected(
    row: WorkspaceMemory, *, mixed: bool = False, semantic_match: bool = False
) -> SelectedMemory:
    return SelectedMemory(
        id=row.id,
        kind=row.kind,
        content=row.content,
        salience=row.salience,
        content_hash=_snapshot_hash(row, mixed=mixed),
        condition=getattr(row, "condition", None),
        scope_tags=tuple(getattr(row, "scope_tags", None) or ()),
        expires_at=_utc_datetime(getattr(row, "expires_at", None)),
        shared_constraint=mixed and row.owner_user_id is None and row.kind == "CONSTRAINT",
        semantic_match=semantic_match,
    )


def _utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _expired(row: WorkspaceMemory, now: datetime) -> bool:
    expiry = _utc_datetime(getattr(row, "expires_at", None))
    return expiry is not None and expiry <= now


def _memory_decay(row: WorkspaceMemory, *, now: datetime) -> float:
    """Return a bounded half-life decay based on actual use when available."""

    anchor = _utc_datetime(getattr(row, "last_used_at", None))
    if anchor is None:
        anchor = _utc_datetime(getattr(row, "created_at", None))
    if anchor is None:
        return 1.0
    age_days = max((now - anchor).total_seconds() / 86_400, 0.0)
    return pow(0.5, age_days / MEMORY_DECAY_HALF_LIFE_DAYS)


def _semantic_hits(scores: dict[UUID, float]) -> dict[UUID, float]:
    """Keep scores closer to the best hit than to the eligible bank's background."""
    if not scores:
        return {}
    floor = _SEMANTIC_MIN_SCORE
    if len(scores) > 1:
        background = median(scores.values())
        peak = max(scores.values())
        if min(scores.values()) == peak:
            return {}
        floor = max(floor, (background + peak) / 2)
    return {key: value for key, value in scores.items() if value >= floor}


def _selection_score(
    row: WorkspaceMemory,
    *,
    terms: list[str],
    semantic_score: float = 0.0,
    hybrid: bool = False,
    now: datetime,
) -> float:
    relevance = _TERM_WEIGHT * _matches(row.content, terms)
    if hybrid and terms:
        # A long query (especially CJK bigrams) must not give lexical
        # evidence an unbounded advantage over a normalized cosine.
        relevance /= len(terms)
    if semantic_score >= _SEMANTIC_MIN_SCORE:
        relevance += _SEMANTIC_WEIGHT * semantic_score
    salience = max(int(getattr(row, "salience", 0)), 0)
    # Bound reinforcement for query hits. Keep the original utility measure
    # for archival, empty queries and ordering the unmatched tail.
    bonus = salience / (1 + salience) if relevance else salience
    return (relevance + _SALIENCE_WEIGHT * bonus) * _memory_decay(row, now=now)


def safe_memory_view(row: WorkspaceMemory) -> WorkspaceMemory:
    """Redact legacy fields without dirtying an attached ORM instance."""
    evidence = (row.provenance or {}).get("evidence")
    unsafe_evidence = evidence is not None and (
        not isinstance(evidence, str) or sensitive_memory_text(evidence)
    )
    unsafe_content = sensitive_memory_text(row.content)
    if not unsafe_content and not unsafe_evidence:
        return row
    values = {
        column.key: getattr(row, column.key) for column in WorkspaceMemory.__mapper__.column_attrs
    }
    if unsafe_content:
        values["content"] = "[REDACTED]"
    values["provenance"] = {k: v for k, v in (row.provenance or {}).items() if k != "evidence"}
    return WorkspaceMemory(**values)


def normalize_candidate(candidate: MemoryCandidate) -> MemoryCandidate | None:
    """Apply the write gate to one proposed statement, or refuse it.

    Returning ``None`` rather than raising is intentional: the extractor is a
    model, a model will occasionally propose rubbish, and one bad candidate in
    a batch of three must not cost the other two.
    """

    content = " ".join((candidate.content or "").split())
    if not MIN_MEMORY_LENGTH <= len(content) <= MAX_MEMORY_LENGTH:
        return None
    if sensitive_memory_text(candidate.content) or restricted_source(candidate.content):
        return None
    kind = (candidate.kind or "FACT").strip().upper()
    if kind not in MEMORY_KINDS:
        return None
    if candidate.evidence is not None and (
        not isinstance(candidate.evidence, str)
        or not candidate.evidence.strip()
        or sensitive_memory_text(candidate.evidence)
        or restricted_source(candidate.evidence)
        or len(candidate.evidence) > MAX_EVIDENCE_LENGTH
    ):
        return None
    return MemoryCandidate(
        content=content,
        kind=kind,
        evidence=candidate.evidence,
        supersedes_id=candidate.supersedes_id,
    )


class SqlAlchemyMemoryStore:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        embedder: TextEmbedder | None = None,
        semantic_threshold: int = 1,
    ) -> None:
        self.session_factory = session_factory
        self._semantic_threshold = max(1, semantic_threshold)
        # Defense in depth for existing composition roots that pass the
        # knowledge API client through as a dense embedder.
        if hasattr(embedder, "base_url") or hasattr(embedder, "api_key"):
            embedder = None
        self._semantic_scorer = SemanticTextScorer(embedder) if embedder is not None else None

    # -- read ------------------------------------------------------------

    async def select(
        self,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        query: str,
        limit: int,
        active_scope_tags: tuple[str, ...] = (),
        include_shared_constraints: bool = False,
        owner_user_id: UUID | None = None,
    ) -> tuple[SelectedMemory, ...]:
        if limit <= 0:
            return ()
        terms = search_terms(query)
        now = datetime.now(UTC)
        async with self.session_factory() as session:
            rows = (
                await session.scalars(
                    select(WorkspaceMemory)
                    .where(
                        WorkspaceMemory.workspace_id == workspace_id,
                        WorkspaceMemory.agent_id == agent_id,
                        _partition(owner_user_id, include_shared_constraints),
                        WorkspaceMemory.status == ACTIVE,
                        or_(
                            WorkspaceMemory.expires_at.is_(None),
                            WorkspaceMemory.expires_at > now,
                        ),
                    )
                    .order_by(WorkspaceMemory.created_at.desc())
                )
            ).all()
        # Scope admission precedes embedding, ranking and the injection limit.
        # With no explicit tags the condition itself is an exact scope key.
        records = []
        active_projects = _projects(active_scope_tags)
        for row in rows:
            if not _safe_for_projection(row):
                continue
            # Earlier versions could reactivate archived rows. Leave historical
            # load() intact, but never select those rows for a new run.
            provenance = getattr(row, "provenance", None) or {}
            if "archived_at" in provenance or "archived_reason" in provenance:
                continue
            condition = getattr(row, "condition", None)
            tags = getattr(row, "scope_tags", None)
            # Ordinary tags are alternatives. A shared tag like "work" must
            # never bypass a project boundary, including one in a condition.
            required = _projects(tuple(tags or ()) + (condition or "",))
            if required and (len(active_projects) != 1 or required != active_projects):
                continue
            records.append(
                ScopedMemoryRecord(
                    str(row.id),
                    row.kind,
                    row.content,
                    condition,
                    tuple(tags or ()) or ((condition,) if condition else ()),
                    getattr(row, "expires_at", None),
                )
            )
        admitted, _ = filter_active_memories(records, now=now, active_scope_tags=active_scope_tags)
        allowed = {rec.memory_id for rec in admitted}
        eligible = [row for row in rows if str(row.id) in allowed]
        scores: dict[UUID, float] = {}
        if self._semantic_scorer and len(eligible) >= self._semantic_threshold and query.strip():
            # Keep batches smaller than the scorer cache. Degrade the entire
            # selection to lexical scoring if even one batch fails.
            for start in range(0, len(eligible), 256):
                batch = eligible[start : start + 256]
                values = self._semantic_scorer.score_documents(query, [r.content for r in batch])
                if values is None or not all(isfinite(v) for v in values):
                    scores.clear()
                    break
                scores.update((r.id, v) for r, v in zip(batch, values, strict=True))

        scores = _semantic_hits(scores)
        mixed = include_shared_constraints and owner_user_id is not None

        def relevant(row: WorkspaceMemory) -> bool:
            return bool(_matches(row.content, terms)) or row.id in scores

        if mixed:
            # Only query-relevant team rules enter a private selection. Never
            # supersede or mutate private preferences across partitions.
            eligible = [r for r in eligible if r.owner_user_id is not None or relevant(r)]
            rules = [r for r in eligible if r.owner_user_id is None]
            if rules:
                # A multi-topic query need not imply a conflict. Require a
                # common query term, or a high-confidence semantic match.
                def overridden(pref: WorkspaceMemory) -> bool:
                    if pref.kind != "PREFERENCE":
                        return False
                    return any(
                        any(
                            t in rule.content.casefold() and t in pref.content.casefold()
                            for t in terms
                        )
                        or min(scores.get(rule.id, 0), scores.get(pref.id, 0))
                        >= _SEMANTIC_CONFLICT_THRESHOLD
                        for rule in rules
                    )

                eligible = [r for r in eligible if not overridden(r)]

        ranked = sorted(
            eligible,
            key=lambda row: (
                mixed and row.owner_user_id is not None,
                not relevant(row),
                -_selection_score(
                    row,
                    terms=terms,
                    semantic_score=scores.get(row.id, 0),
                    hybrid=bool(scores),
                    now=now,
                ),
                -_memory_decay(row, now=now),
                -row.salience,
                -row.created_at.timestamp(),
                str(row.id),
            ),
        )
        return tuple(
            _selected(row, mixed=mixed, semantic_match=row.id in scores) for row in ranked[:limit]
        )

    async def load(
        self,
        *,
        workspace_id: UUID,
        memory_ids: tuple[UUID, ...],
        agent_id: UUID | None = None,
        owner_user_id: UUID | None = None,
        include_shared_constraints: bool = False,
        memory_content_hashes: Mapping[UUID | str, str] | None = None,
    ) -> tuple[SelectedMemory, ...]:
        """Re-read a frozen selection, in the order it was frozen.

        A run replaying its own snapshot must see what it saw, including rows
        that have since been superseded or invalidated: the snapshot records
        what the model was told, and rewriting history to be tidier would make
        the run log a worse answer to "why did it say that" than it is now.
        """

        if not memory_ids:
            if memory_content_hashes:
                raise MemorySnapshotIntegrityError(
                    "The frozen memory snapshot contains unexpected content hashes."
                )
            return ()
        async with self.session_factory() as session:
            rows = (
                await session.scalars(
                    select(WorkspaceMemory).where(
                        WorkspaceMemory.workspace_id == workspace_id,
                        WorkspaceMemory.id.in_(memory_ids),
                        _partition(owner_user_id, include_shared_constraints),
                        *((WorkspaceMemory.agent_id == agent_id,) if agent_id else ()),
                    )
                )
            ).all()
        mixed = include_shared_constraints and owner_user_id is not None
        by_id = {
            row.id: row
            for row in rows
            if _safe_for_projection(row) and content_hash(row.content) == row.content_hash
        }
        if memory_content_hashes is None:
            # ID-only snapshots can verify the current row, not historical text equality.
            # Preserve frozen order and never replace an unavailable row with a new hit.
            return tuple(_selected(by_id[key], mixed=mixed) for key in memory_ids if key in by_id)
        if len(set(memory_ids)) != len(memory_ids) or len(by_id) != len(set(memory_ids)):
            raise MemorySnapshotIntegrityError(
                "The frozen memory snapshot references a missing or duplicate memory."
            )
        expected_keys = {str(key) for key in memory_content_hashes}
        if len(memory_content_hashes) != len(memory_ids) or expected_keys != {
            str(key) for key in memory_ids
        }:
            raise MemorySnapshotIntegrityError(
                "The frozen memory snapshot hash set does not match its memory ids."
            )
        selected: list[SelectedMemory] = []
        for key in memory_ids:
            row = by_id.get(key)
            expected = memory_content_hashes.get(key) or memory_content_hashes.get(str(key))
            if (
                row is None
                or not isinstance(expected, str)
                or (
                    _snapshot_hash(row, mixed=mixed) != expected
                    and _snapshot_hash(row, mixed=mixed, legacy=True) != expected
                )
            ):
                raise MemorySnapshotIntegrityError(
                    "The frozen memory snapshot does not match the stored memory."
                )
            selected.append(_selected(row, mixed=mixed))
        return tuple(selected)

    async def list_for_agent(
        self,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[tuple[WorkspaceMemory, ...], int]:
        statement = select(WorkspaceMemory).where(
            WorkspaceMemory.workspace_id == workspace_id,
            WorkspaceMemory.agent_id == agent_id,
        )
        counter = (
            select(func.count())
            .select_from(WorkspaceMemory)
            .where(
                WorkspaceMemory.workspace_id == workspace_id,
                WorkspaceMemory.agent_id == agent_id,
            )
        )
        if status is not None:
            statement = statement.where(WorkspaceMemory.status == status)
            counter = counter.where(WorkspaceMemory.status == status)
        async with self.session_factory() as session:
            total = int(await session.scalar(counter) or 0)
            rows = (
                await session.scalars(
                    statement.order_by(
                        WorkspaceMemory.status,
                        WorkspaceMemory.salience.desc(),
                        WorkspaceMemory.created_at.desc(),
                    )
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
            for row in rows:
                session.expunge(row)
        return tuple(safe_memory_view(row) for row in rows), total

    async def get(self, *, workspace_id: UUID, memory_id: UUID) -> WorkspaceMemory | None:
        async with self.session_factory() as session:
            row = await session.scalar(
                select(WorkspaceMemory).where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id == memory_id,
                )
            )
            if row is not None:
                session.expunge(row)
        return safe_memory_view(row) if row is not None else None

    # -- write -----------------------------------------------------------

    async def touch(self, *, workspace_id: UUID, memory_ids: tuple[UUID, ...]) -> None:
        """Record that these rows were actually injected somewhere.

        Separate from selection so that a read is a read. ``last_used_at`` is
        what makes decay defensible later: a memory nobody has needed in months
        is a different thing from a memory that was written months ago.
        """

        if not memory_ids:
            return
        async with self.session_factory() as session:
            await session.execute(
                update(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id.in_(memory_ids),
                )
                .values(last_used_at=datetime.now(UTC))
            )
            await session.commit()

    async def govern_active_memories(
        self,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        owner_user_id: UUID | None = None,
        max_active: int = MAX_ACTIVE_MEMORIES_PER_OWNER,
        now: datetime | None = None,
        nowait: bool = False,
    ) -> int:
        """Apply stale-memory and active-count governance to one owner scope.

        Automatic archival uses the existing ``SUPERSEDED`` state because the
        schema has no separate archive status. ``superseded_by_id`` stays NULL
        and provenance records why the row left the active set.
        """

        if max_active < 0:
            raise ValueError("max_active must be non-negative")
        current_time = _utc_datetime(now) or datetime.now(UTC)
        async with self.session_factory() as session:
            if not await _lock_partition(
                session, workspace_id, agent_id, owner_user_id, nowait=nowait
            ):
                return 0
            archived = await self._govern_active_memories(
                session,
                workspace_id=workspace_id,
                agent_id=agent_id,
                owner_user_id=owner_user_id,
                max_active=max_active,
                now=current_time,
                nowait=nowait,
            )
            await session.commit()
        return archived

    async def record(
        self,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        thread_id: UUID | None,
        source_run_id: UUID | None,
        candidates: tuple[MemoryCandidate, ...],
        owner_user_id: UUID | None = None,
        extraction_claim_token: UUID | None = None,
    ) -> tuple[UUID, ...]:
        """Write the surviving candidates and return what was created.

        Each source run may contribute a statement at most once. Reinforcement,
        not duplication: a distinct run can bump salience, while a redelivery
        of the same run cannot.
        """

        accepted: list[MemoryCandidate] = []
        seen: set[str] = set()
        for candidate in candidates:
            normalized = normalize_candidate(candidate)
            if normalized is None:
                continue
            digest = content_hash(normalized.content)
            if digest in seen:
                continue
            seen.add(digest)
            accepted.append(normalized)
            if len(accepted) >= MAX_MEMORIES_PER_TURN:
                break
        if not accepted and extraction_claim_token is None:
            # Governance is independent of admission. A run containing only
            # rejected candidates still provides a safe opportunity to archive
            # stale or overflowing active rows.
            await self.govern_active_memories(
                workspace_id=workspace_id,
                agent_id=agent_id,
                owner_user_id=owner_user_id,
            )
            return ()

        created: list[UUID] = []
        async with self.session_factory() as session:
            if source_run_id is not None:
                # Serialize redeliveries of this run before reading existing
                # memories. The contribution key is still the database
                # arbiter; this lock prevents both racers taking the
                # "existing row" fast path and each incrementing salience.
                # PostgreSQL cannot lock rows that do not exist yet, and an
                # advisory transaction lock covers both the insert and the
                # existing-row reinforcement paths without serializing
                # unrelated agents.
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"memory:{workspace_id}:{source_run_id}"},
                )
            await _lock_partition(session, workspace_id, agent_id, owner_user_id)
            if extraction_claim_token is not None:
                # Reconciliation can rotate the token while the recorder waits
                # for a busy partition. Fence the actual write through commit.
                owned = await session.scalar(
                    select(MemoryExtractionJob.claim_token)
                    .where(
                        MemoryExtractionJob.workspace_id == workspace_id,
                        MemoryExtractionJob.agent_run_id == source_run_id,
                        MemoryExtractionJob.status == "RUNNING",
                        MemoryExtractionJob.claim_token == extraction_claim_token,
                        MemoryExtractionJob.claimed_at.is_not(None),
                        MemoryExtractionJob.candidate_payload.is_not(None),
                    )
                    .with_for_update()
                )
                if owned != extraction_claim_token:
                    return ()
            contributed: set[str] = set()
            if source_run_id is not None:
                contributed = set(
                    (
                        await session.scalars(
                            select(MemoryContribution.content_hash).where(
                                MemoryContribution.workspace_id == workspace_id,
                                MemoryContribution.agent_run_id == source_run_id,
                                MemoryContribution.content_hash.in_(seen),
                            )
                        )
                    ).all()
                )
                accepted = [
                    candidate
                    for candidate in accepted
                    if content_hash(candidate.content) not in contributed
                ]
            matches = (
                await session.scalars(
                    select(WorkspaceMemory).where(
                        WorkspaceMemory.workspace_id == workspace_id,
                        WorkspaceMemory.agent_id == agent_id,
                        WorkspaceMemory.owner_user_id == owner_user_id,
                        WorkspaceMemory.content_hash.in_(
                            [content_hash(item.content) for item in accepted]
                        ),
                    )
                )
            ).all()
            existing = {row.content_hash: row for row in matches if row.status == ACTIVE}
            retired = {row.content_hash for row in matches if row.status != ACTIVE}
            for candidate in accepted:
                digest = content_hash(candidate.content)
                previous = existing.get(digest)
                # Extraction cannot revive an archived, corrected or revoked
                # statement under a fresh id. Explicit manual creation can.
                if previous is None and digest in retired:
                    continue
                if previous is not None:
                    if previous.condition or previous.scope_tags:
                        continue
                    if source_run_id is not None:
                        await self._claim_contribution(
                            session,
                            workspace_id=workspace_id,
                            source_run_id=source_run_id,
                            memory_id=previous.id,
                            digest=digest,
                            increment_salience=True,
                        )
                    else:
                        previous.salience += 1
                    continue
                row = WorkspaceMemory(
                    # Assigned here rather than left to the column default,
                    # which SQLAlchemy only applies at flush: reading `row.id`
                    # straight after `add` would otherwise hand every caller a
                    # tuple of None.
                    id=uuid4(),
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    owner_user_id=owner_user_id,
                    thread_id=thread_id,
                    source_run_id=source_run_id,
                    content=candidate.content,
                    content_hash=digest,
                    kind=candidate.kind,
                    status=ACTIVE,
                    provenance={
                        **(
                            {"extracted_from_run": str(source_run_id)}
                            if source_run_id is not None
                            else {}
                        ),
                        **(
                            {"evidence": candidate.evidence}
                            if candidate.evidence is not None
                            else {}
                        ),
                    },
                )
                try:
                    async with session.begin_nested():
                        session.add(row)
                        await session.flush()
                except IntegrityError:
                    # Only this candidate loses its savepoint. Another writer
                    # won the partial unique active-hash race; reinforce that
                    # row while allowing siblings in this batch to commit.
                    previous = await session.scalar(
                        select(WorkspaceMemory).where(
                            WorkspaceMemory.workspace_id == workspace_id,
                            WorkspaceMemory.agent_id == agent_id,
                            WorkspaceMemory.owner_user_id == owner_user_id,
                            WorkspaceMemory.status == ACTIVE,
                            WorkspaceMemory.content_hash == digest,
                        )
                    )
                    if previous is not None:
                        if previous.condition or previous.scope_tags:
                            continue
                        if source_run_id is not None:
                            await self._claim_contribution(
                                session,
                                workspace_id=workspace_id,
                                source_run_id=source_run_id,
                                memory_id=previous.id,
                                digest=digest,
                                increment_salience=True,
                            )
                        else:
                            previous.salience += 1
                        continue
                    raise
                if source_run_id is not None:
                    await self._claim_contribution(
                        session,
                        workspace_id=workspace_id,
                        source_run_id=source_run_id,
                        memory_id=row.id,
                        digest=digest,
                        increment_salience=False,
                    )
                if candidate.supersedes_id is not None and candidate.supersedes_id != row.id:
                    await session.execute(
                        update(WorkspaceMemory)
                        .where(
                            WorkspaceMemory.workspace_id == workspace_id,
                            WorkspaceMemory.agent_id == agent_id,
                            WorkspaceMemory.owner_user_id == owner_user_id,
                            WorkspaceMemory.condition.is_(None),
                            WorkspaceMemory.scope_tags.is_(None),
                            WorkspaceMemory.id == candidate.supersedes_id,
                            WorkspaceMemory.status == ACTIVE,
                        )
                        .values(status=SUPERSEDED, superseded_by_id=row.id)
                    )
                if candidate.kind in _CONFLICT_CHECK_KINDS:
                    await self._supersede_conflicts(
                        session,
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        owner_user_id=owner_user_id,
                        new_row=row,
                    )
                created.append(row.id)
            await self._govern_active_memories(
                session,
                workspace_id=workspace_id,
                agent_id=agent_id,
                owner_user_id=owner_user_id,
                max_active=MAX_ACTIVE_MEMORIES_PER_OWNER,
                now=datetime.now(UTC),
            )
            await session.commit()
        return tuple(created)

    @staticmethod
    async def _locked_active_rows(
        session: AsyncSession,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        owner_user_id: UUID | None,
        nowait: bool = False,
    ) -> Sequence[WorkspaceMemory]:
        return (
            await session.scalars(
                select(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.agent_id == agent_id,
                    WorkspaceMemory.owner_user_id == owner_user_id,
                    WorkspaceMemory.status == ACTIVE,
                )
                .order_by(WorkspaceMemory.id)
                .with_for_update(nowait=nowait)
                .execution_options(populate_existing=True)
            )
        ).all()

    @staticmethod
    def _archive_victims(
        rows: Sequence[WorkspaceMemory], *, max_active: int, now: datetime
    ) -> list[tuple[WorkspaceMemory, str]]:
        archive_cutoff = now - timedelta(days=MEMORY_ARCHIVE_AFTER_DAYS)
        stale = [
            row
            for row in rows
            if (_utc_datetime(getattr(row, "last_used_at", None)) or _utc_datetime(row.created_at))
            < archive_cutoff
            and row.salience <= MEMORY_ARCHIVE_MAX_SALIENCE
        ]
        victims: list[tuple[WorkspaceMemory, str]] = [(row, "stale_low_value") for row in stale]
        stale_ids = {row.id for row in stale}
        remaining = [row for row in rows if row.id not in stale_ids]
        if len(remaining) > max_active:
            overflow = sorted(
                remaining,
                key=lambda row: (
                    not _expired(row, now),
                    _selection_score(row, terms=[], now=now),
                    _utc_datetime(getattr(row, "last_used_at", None))
                    or _utc_datetime(row.created_at),
                    _utc_datetime(row.created_at),
                    str(row.id),
                ),
            )[: len(remaining) - max_active]
            victims.extend((row, "active_limit") for row in overflow)
        return victims

    @staticmethod
    async def _archive(
        session: AsyncSession, victims: list[tuple[WorkspaceMemory, str]], now: datetime
    ) -> int:
        for row, reason in victims:
            row.status = SUPERSEDED
            row.superseded_by_id = None
            row.provenance = {
                **(safe_memory_view(row).provenance or {}),
                "archived_reason": reason,
                "archived_at": now.isoformat(),
            }
        if victims:
            await session.flush()
        return len(victims)

    @classmethod
    async def _govern_active_memories(
        cls,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        owner_user_id: UUID | None,
        max_active: int,
        now: datetime,
        nowait: bool = False,
    ) -> int:
        rows = await cls._locked_active_rows(
            session,
            workspace_id=workspace_id,
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            nowait=nowait,
        )
        victims = cls._archive_victims(rows, max_active=max_active, now=now)
        return await cls._archive(session, victims, now)

    async def _supersede_conflicts(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        owner_user_id: UUID | None,
        new_row: WorkspaceMemory,
    ) -> None:
        """Mark older active memories of the same kind that conflict with ``new_row``."""
        peers = (
            await session.scalars(
                select(WorkspaceMemory).where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.agent_id == agent_id,
                    WorkspaceMemory.owner_user_id == owner_user_id,
                    WorkspaceMemory.status == ACTIVE,
                    WorkspaceMemory.condition.is_(None),
                    WorkspaceMemory.scope_tags.is_(None),
                    WorkspaceMemory.kind == new_row.kind,
                    WorkspaceMemory.id != new_row.id,
                )
            )
        ).all()
        peers = [peer for peer in peers if not sensitive_memory_text(peer.content)]
        if not peers:
            return
        peers = _recall_conflict_candidates(
            new_row.content,
            peers,
            semantic_scorer=self._semantic_scorer,
        )
        conflicting_ids = _detect_conflicting_ids(
            new_row.content,
            peers,
            semantic_scorer=self._semantic_scorer,
        )
        if not conflicting_ids:
            return
        await session.execute(
            update(WorkspaceMemory)
            .where(
                WorkspaceMemory.workspace_id == workspace_id,
                WorkspaceMemory.id.in_(conflicting_ids),
                WorkspaceMemory.status == ACTIVE,
            )
            .values(status=SUPERSEDED, superseded_by_id=new_row.id)
        )

    async def _claim_contribution(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        source_run_id: UUID,
        memory_id: UUID,
        digest: str,
        increment_salience: bool,
    ) -> None:
        """Atomically count one run's contribution and reinforce once.

        The savepoint is nested so a duplicate source contribution rolls back
        only itself. A PostgreSQL unique primary key serializes simultaneous
        redeliveries; the winner optionally increments salience and every
        loser observes the existing claim and performs no second increment. A
        brand-new row starts at salience 1, so recording its first
        contribution must not count that same run twice.
        """

        try:
            async with session.begin_nested():
                session.add(
                    MemoryContribution(
                        workspace_id=workspace_id,
                        agent_run_id=source_run_id,
                        content_hash=digest,
                        memory_id=memory_id,
                    )
                )
                await session.flush()
                if increment_salience:
                    await session.execute(
                        update(WorkspaceMemory)
                        .where(
                            WorkspaceMemory.workspace_id == workspace_id,
                            WorkspaceMemory.id == memory_id,
                        )
                        .values(salience=WorkspaceMemory.salience + 1)
                    )
        except IntegrityError:
            # This run already contributed this statement. Do not increment.
            return

    async def supersede(
        self, *, workspace_id: UUID, memory_id: UUID, superseded_by_id: UUID
    ) -> bool:
        """Reserved internal transition; automatic extraction never calls it."""
        if superseded_by_id == memory_id:
            return False
        async with self.session_factory() as session:
            pair = (
                await session.scalars(
                    select(WorkspaceMemory)
                    .where(
                        WorkspaceMemory.workspace_id == workspace_id,
                        WorkspaceMemory.id.in_((memory_id, superseded_by_id)),
                        WorkspaceMemory.status == ACTIVE,
                    )
                    .order_by(WorkspaceMemory.id)
                    .with_for_update()
                )
            ).all()
            if len(pair) != 2 or any(
                getattr(pair[0], field) != getattr(pair[1], field)
                for field in ("agent_id", "owner_user_id", "condition", "scope_tags")
            ):
                return False
            result = await session.execute(
                update(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id == memory_id,
                    WorkspaceMemory.status == ACTIVE,
                )
                .values(status=SUPERSEDED, superseded_by_id=superseded_by_id)
            )
            await session.commit()
        return bool(result.rowcount)

    async def invalidate(self, *, workspace_id: UUID, memory_id: UUID) -> bool:
        """Human override. Never a DELETE -- see the module docstring."""

        async with self.session_factory() as session:
            result = await session.execute(
                update(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id == memory_id,
                    WorkspaceMemory.status == ACTIVE,
                )
                .values(status=INVALIDATED)
            )
            await session.commit()
        return bool(result.rowcount)

    @classmethod
    async def _reactivate_locked(
        cls, session: AsyncSession, row: WorkspaceMemory, *, max_active: int
    ) -> str | None:
        """Caller holds the partition and target locks. A refusal changes no rows."""
        if (
            row.status != INVALIDATED
            or row.superseded_by_id is not None
            or {"archived_at", "archived_reason"}.intersection(row.provenance or {})
        ):
            return "MEMORY_NOT_INVALIDATED"
        active = await cls._locked_active_rows(
            session,
            workspace_id=row.workspace_id,
            agent_id=row.agent_id,
            owner_user_id=row.owner_user_id,
        )
        now = datetime.now(UTC)
        if _expired(row, now):
            return "MEMORY_EXPIRED"
        if any(peer.content_hash == row.content_hash for peer in active):
            return "MEMORY_ALREADY_ACTIVE"
        if row.kind in _CONFLICT_CHECK_KINDS:
            peers = [
                peer
                for peer in active
                if peer.kind == row.kind
                and peer.condition == row.condition
                and peer.scope_tags == row.scope_tags
                and not _expired(peer, now)
            ]
            # Either the disabled statement or a newer one can contain the
            # replacement cue. Restoring history must not undo a correction.
            if _detect_conflicting_ids(row.content, peers, semantic_scorer=None) or any(
                _detect_conflicting_ids(peer.content, [row], semantic_scorer=None) for peer in peers
            ):
                return "MEMORY_CONFLICT"
        victims = cls._archive_victims([*active, row], max_active=max_active, now=now)
        if any(victim.id == row.id for victim, _ in victims):
            return "MEMORY_ARCHIVE_CONFLICT"
        row.status = ACTIVE
        await cls._archive(session, victims, now)
        return None

    async def reactivate(self, *, workspace_id: UUID, memory_id: UUID) -> bool:
        async with self.session_factory() as session:
            # Read only the routing key before taking the partition lock.
            key = (
                await session.execute(
                    select(WorkspaceMemory.agent_id, WorkspaceMemory.owner_user_id).where(
                        WorkspaceMemory.workspace_id == workspace_id,
                        WorkspaceMemory.id == memory_id,
                    )
                )
            ).one_or_none()
            if key is None:
                return False
            await _lock_partition(session, workspace_id, key.agent_id, key.owner_user_id)
            row = await session.scalar(
                select(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id == memory_id,
                    WorkspaceMemory.agent_id == key.agent_id,
                    WorkspaceMemory.owner_user_id == key.owner_user_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None or await self._reactivate_locked(
                session, row, max_active=MAX_ACTIVE_MEMORIES_PER_OWNER
            ):
                return False
            await session.commit()
        return True


def _detect_conflicting_ids(
    new_content: str,
    peers: list[WorkspaceMemory],
    *,
    semantic_scorer: SemanticTextScorer | None,
) -> list[UUID]:
    """Identify older active memories superseded by ``new_content``.

    Two conservative signals avoid false positives while catching real preference
    or constraint updates:
    1. Semantic similarity >= 0.78 when an embedder is configured.
    2. Explicit replacement/override wording combined with topical term overlap.
    """
    conflicting: list[UUID] = []
    seen_ids: set[UUID] = set()

    if semantic_scorer is not None:
        scores = semantic_scorer.score_documents(new_content, [p.content for p in peers])
        if scores is not None:
            for peer, score in zip(peers, scores, strict=True):
                if score >= _SEMANTIC_CONFLICT_THRESHOLD:
                    conflicting.append(peer.id)
                    seen_ids.add(peer.id)

    if _REPLACEMENT_CUE_RE.search(new_content):
        new_terms = set(search_terms(new_content))
        if new_terms:
            for peer in peers:
                if peer.id in seen_ids:
                    continue
                peer_terms = set(search_terms(peer.content))
                if not peer_terms:
                    continue
                overlap = len(new_terms & peer_terms)
                union = len(new_terms | peer_terms)
                if overlap >= 2 or (union > 0 and (overlap / union) >= 0.4):
                    conflicting.append(peer.id)
                    seen_ids.add(peer.id)

    return conflicting


def _recall_conflict_candidates(
    new_content: str,
    peers: list[WorkspaceMemory],
    *,
    semantic_scorer: SemanticTextScorer | None,
) -> list[WorkspaceMemory]:
    """Recall a bounded, relevant conflict neighborhood before judging it."""

    if len(peers) <= MAX_CONFLICT_CANDIDATES:
        return peers
    if semantic_scorer is not None:
        scores = semantic_scorer.score_documents(new_content, [peer.content for peer in peers])
        if scores is not None:
            return [
                peer
                for peer, _ in sorted(
                    zip(peers, scores, strict=True),
                    key=lambda pair: (
                        -pair[1],
                        -getattr(pair[0], "salience", 0),
                        -_utc_datetime(pair[0].created_at).timestamp(),
                    ),
                )[:MAX_CONFLICT_CANDIDATES]
            ]

    terms = search_terms(new_content)
    return sorted(
        peers,
        key=lambda peer: (
            -_matches(peer.content, terms),
            -getattr(peer, "salience", 0),
            -_utc_datetime(peer.created_at).timestamp(),
        ),
    )[:MAX_CONFLICT_CANDIDATES]


def _matches(content: str, terms: list[str]) -> int:
    if not terms:
        return 0
    haystack = content.casefold()
    return sum(1 for term in terms if term in haystack)


__all__ = [
    "ACTIVE",
    "INVALIDATED",
    "MAX_ACTIVE_MEMORIES_PER_OWNER",
    "MAX_CONFLICT_CANDIDATES",
    "MEMORY_ARCHIVE_AFTER_DAYS",
    "MEMORY_ARCHIVE_MAX_SALIENCE",
    "MEMORY_DECAY_HALF_LIFE_DAYS",
    "SUPERSEDED",
    "SqlAlchemyMemoryStore",
    "content_hash",
    "normalize_candidate",
]
