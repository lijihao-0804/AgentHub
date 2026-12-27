"""Turn one finished thread turn into long-term memory, off the hot path.

This task keeps extraction off the answer's latency path; its model calls can
incur fees. The run has already
committed its status and the answer is already on its way back; everything here
happens afterwards, in a different process, and is allowed to fail silently. A
turn that succeeded and then produced no memory is a turn that succeeded.

Three checks are re-done here rather than trusted from the message, for the
same reason ``execute_agent_run`` re-derives permissions: a queue message is an
identifier, not an authorization.

* The run must still be SUCCEEDED and still belong to a thread.
* The *published version* must have ``memory.long_term_memory`` on. The API
  enqueues without reading the spec, so this is the only place the switch is
  actually enforced -- a replayed or forged message cannot make an agent learn
  something it was not configured to learn.
* Everything the model proposes goes through the write gate in
  ``packages.memory.store``, which is what decides length, kind and duplicates.

Extraction defaults to the published agent plan. An explicitly bound extractor
uses only its frozen model chain and admission contract after integrity checks.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from functools import partial
from uuid import UUID, uuid4

from sqlalchemy import func, null, select, text, update
from sqlalchemy.exc import IntegrityError

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_gateway_options
from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
    ContextMessage,
)
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.control_plane.models import User
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.composition import production_retrieval_components
from packages.memory.admission import (
    admit_shared_candidates,
    recover_shared_candidates,
    shared_candidate_payload,
    shared_candidate_source,
)
from packages.memory.contracts import MemoryCandidate, SelectedMemory
from packages.memory.extraction import (
    MAX_EXISTING_CONTEXT_MEMORIES,
    TurnForExtraction,
    extraction_request,
    parse_candidates,
)
from packages.memory.models import MemoryExtractionJob
from packages.memory.queue import MEMORY_EXTRACTION_TASK_NAME, CeleryMemoryWriteQueue
from packages.memory.store import SqlAlchemyMemoryStore, normalize_candidate
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.observability import ProductionTraceSink
from packages.observability.instrumentation import (
    memory_extraction_outcome,
    memory_extraction_price,
)

logger = logging.getLogger(__name__)
AGENT_RUN_PERMISSION = "agent_run"
AGENT_EDIT_PERMISSION = "agent_edit"
MEMORY_RECONCILE_STALE_AFTER = timedelta(minutes=5)
_RENEW_SECONDS = MEMORY_RECONCILE_STALE_AFTER.total_seconds() / 5


def _conflict_store(factory, settings):
    # Only recall uses embeddings. Similarity alone must not retire a memory.
    if (
        getattr(settings, "memory_semantic_enabled", False) is True
        and getattr(settings, "knowledge_embedding_provider", None) == "local"
    ):
        try:
            dense = production_retrieval_components(settings).dense
            if isinstance(dense, BgeM3DenseEmbedder):
                return SqlAlchemyMemoryStore(factory, embedder=dense)
        except Exception:
            logger.warning("memory_extraction_local_embedding_unavailable")
    return SqlAlchemyMemoryStore(factory)


class _ExtractionPhase(Enum):
    PREPARING = auto()
    MODEL_CALL_POSSIBLE = auto()
    RESPONSE_RECEIVED = auto()
    CANDIDATES_READY = auto()


def _serialize_private_candidates(candidates: tuple[MemoryCandidate, ...]) -> list[dict]:
    serialized: list[dict] = []
    for raw in candidates:
        candidate = normalize_candidate(raw)
        if candidate is None or candidate.evidence is None:
            continue
        item = asdict(candidate)
        if candidate.supersedes_id is not None:
            item["supersedes_id"] = str(candidate.supersedes_id)
        else:
            item.pop("supersedes_id", None)
        serialized.append(item)
    return serialized


def _deserialize_private_candidates(
    stored_payload: list[dict], *, user_input: str
) -> tuple[MemoryCandidate, ...]:
    if not isinstance(stored_payload, list):
        raise ValueError("Invalid memory payload")
    restored: list[MemoryCandidate] = []
    malformed = False
    for item in stored_payload:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("content"), str)
            or not isinstance(item.get("kind"), str)
            or not isinstance(item.get("evidence"), str)
            or not item["evidence"].strip()
            or item["evidence"] not in user_input
        ):
            malformed = True
            continue
        raw_supersedes = item.get("supersedes_id")
        supersedes_id: UUID | None = None
        if isinstance(raw_supersedes, str) and raw_supersedes.strip():
            try:
                supersedes_id = UUID(raw_supersedes.strip())
            except ValueError:
                supersedes_id = None
        candidate = normalize_candidate(
            MemoryCandidate(
                content=item["content"],
                kind=item["kind"],
                evidence=item.get("evidence"),
                supersedes_id=supersedes_id,
            )
        )
        if candidate is not None:
            restored.append(candidate)
    if malformed and not restored:
        raise ValueError("Invalid memory candidate")
    return tuple(restored)


def _owner_lock_key(workspace_id: UUID, run_id: UUID) -> str:
    return f"memory-extraction:{workspace_id}:{run_id}"


async def _try_own_extraction(session, workspace_id: UUID, run_id: UUID) -> bool:
    # Serialize the short claim transaction (including an absent row) with
    # other claimants and workers still using the previous locking protocol.
    return bool(
        await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": _owner_lock_key(workspace_id, run_id)},
        )
    )


async def _authorized_memory_context(session, *, principal, workspace_id):
    try:
        actor = UUID(str(principal.user_id))
    except ValueError:
        return None
    if await session.scalar(select(User.is_active).where(User.id == actor)) is not True:
        return None
    try:
        context = (
            await TenantService().get_workspace_access(
                session, principal=principal, workspace_id=workspace_id
            )
        ).context
    except AgentHubError as error:
        if error.status_code not in {403, 404}:
            raise
        return None
    if (
        context is None
        or context.user_id != str(actor)
        or context.workspace_id != str(workspace_id)
        or AGENT_RUN_PERMISSION not in context.permissions
    ):
        return None
    return context


def _uncertain_send(job: MemoryExtractionJob) -> bool:
    return job.candidate_payload is None and (
        job.provider_call_possible is True
        or (job.status == "RUNNING" and job.provider_call_possible is None)
    )


def _update_claim(workspace_id: UUID, run_id: UUID, claim_token: UUID):
    """Every worker mutation is conditional on its still-live claim."""
    return update(MemoryExtractionJob).where(
        MemoryExtractionJob.workspace_id == workspace_id,
        MemoryExtractionJob.agent_run_id == run_id,
        MemoryExtractionJob.status == "RUNNING",
        MemoryExtractionJob.claim_token == claim_token,
        MemoryExtractionJob.claimed_at.is_not(None),
    )


async def _claim_extraction(
    factory, *, workspace_id: UUID, run_id: UUID
) -> MemoryExtractionJob | None:
    """Create or resume a job without ever repeating an uncertain send.

    Each owner receives a fresh token. Only an explicitly pre-handoff claim or
    an already persisted candidate permits recovery. A legacy RUNNING row with
    neither piece of evidence remains uncertain.
    """

    async with factory() as session:
        if not await _try_own_extraction(session, workspace_id, run_id):
            return None
        job = await session.scalar(
            select(MemoryExtractionJob)
            .where(
                MemoryExtractionJob.workspace_id == workspace_id,
                MemoryExtractionJob.agent_run_id == run_id,
            )
            .with_for_update()
        )
        if job is None:
            # Creation and claim share one INSERT/commit. A two-step PENDING ->
            # RUNNING transition lets a concurrent loser claim the row between
            # those commits and send the same private model request twice.
            job = MemoryExtractionJob(
                workspace_id=workspace_id,
                agent_run_id=run_id,
                status="RUNNING",
                claimed_at=datetime.now(UTC),
                claim_token=uuid4(),
                provider_call_possible=False,
            )
            session.add(job)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return None
            return job
        if job.status not in {"PENDING", "RUNNING"}:
            return None
        # A duplicate delivery is not evidence of a crash. Only the stale
        # reconciler may release a live token, including during recording.
        if job.status == "RUNNING" and job.claim_token is not None and job.claimed_at is not None:
            return None
        if _uncertain_send(job):
            job.status = "FAILED"
            job.failure_code = "MEMORY_EXTRACTION_OUTCOME_UNKNOWN"
            job.completed_at = datetime.now(UTC)
            job.claimed_at = None
            await session.commit()
            memory_extraction_outcome("unknown")
            return None
        if job.candidate_payload is not None:
            # Recovery can only record, even for a legacy pre-handoff flag.
            job.provider_call_possible = True
        elif job.status == "PENDING":
            job.provider_call_possible = False
        job.status = "RUNNING"
        job.claim_token = uuid4()
        job.claimed_at = datetime.now(UTC)
        job.failure_code = None
        await session.commit()
        return job


async def _mark_provider_handoff(
    factory, *, workspace_id: UUID, run_id: UUID, claim_token: UUID
) -> bool:
    """Commit the current claim's single transition before a provider adapter can bill."""
    async with factory() as session:
        marked = await session.execute(
            _update_claim(workspace_id, run_id, claim_token)
            .where(MemoryExtractionJob.provider_call_possible.is_(False))
            .values(provider_call_possible=True)
        )
        await session.commit()
        return marked.rowcount == 1


async def _renew_provider_claim(
    factory, *, workspace_id: UUID, run_id: UUID, claim_token: UUID
) -> None:
    """Keep slow calls live without pinning a connection between heartbeats."""
    while True:
        await asyncio.sleep(_RENEW_SECONDS)
        try:
            async with factory() as session:
                renewed = await session.execute(
                    _update_claim(workspace_id, run_id, claim_token)
                    .where(MemoryExtractionJob.provider_call_possible.is_(True))
                    .values(updated_at=func.now())
                )
                await session.commit()
                if renewed.rowcount != 1:
                    return
        except Exception:
            # A late response must still pass the token and state check below.
            logger.warning("memory_extraction_renewal_failed")


async def _finish_extraction(
    factory,
    *,
    workspace_id: UUID,
    run_id: UUID,
    claim_token: UUID,
    status: str,
    failure_code: str | None = None,
    empty: bool = False,
    read_session=None,
) -> bool:
    # Early exits already own a read session. Never check out a second
    # connection while waiting to write their terminal status.
    scope = nullcontext(read_session) if read_session is not None else factory()
    async with scope as session:
        values = {
            "status": status,
            "completed_at": None if status == "RUNNING" else datetime.now(UTC),
            "claimed_at": None,
            "failure_code": failure_code,
        }
        if status in {"SKIPPED", "FAILED"}:
            # SQL NULL, not a JSON null that looks like a recoverable payload.
            values["candidate_payload"] = null()
        result = await session.execute(
            _update_claim(workspace_id, run_id, claim_token).values(**values)
        )
        await session.commit()
        if result.rowcount == 1 and status != "RUNNING":
            if failure_code == "MEMORY_EXTRACTION_OUTCOME_UNKNOWN":
                memory_extraction_outcome("unknown")
            elif status == "COMPLETED" and empty:
                memory_extraction_outcome("empty")
            else:
                memory_extraction_outcome(status.lower())
        return result.rowcount == 1


async def _rewrite_candidate_payload(
    factory,
    *,
    workspace_id: UUID,
    run_id: UUID,
    claim_token: UUID,
    payload: list[dict[str, str]],
) -> bool:
    async with factory() as session:
        rewritten = await session.execute(
            _update_claim(workspace_id, run_id, claim_token).values(candidate_payload=payload)
        )
        await session.commit()
        return rewritten.rowcount == 1


@celery_app.task(
    bind=True,
    name=MEMORY_EXTRACTION_TASK_NAME,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def extract_run_memories(_task, workspace_id: str, run_id: str, request_id: str) -> None:
    try:
        parsed_workspace_id = UUID(workspace_id)
        parsed_run_id = UUID(run_id)
    except ValueError:
        return
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _extract_run_memories(
            settings,
            workspace_id=parsed_workspace_id,
            run_id=parsed_run_id,
            request_id=request_id,
            session_factory=factory,
        ),
        settings=settings,
    )


async def _extract_run_memories(
    settings: Settings,
    *,
    workspace_id: UUID,
    run_id: UUID,
    request_id: str,
    session_factory=None,
) -> None:
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        await _extract_owned_memories(
            settings,
            factory,
            workspace_id=workspace_id,
            run_id=run_id,
            request_id=request_id,
        )
    finally:
        if engine is not None:
            await engine.dispose()


async def _extract_owned_memories(
    settings,
    factory,
    *,
    workspace_id: UUID,
    run_id: UUID,
    request_id: str,
) -> None:
    phase = _ExtractionPhase.PREPARING
    job = None
    try:
        job = await _claim_extraction(factory, workspace_id=workspace_id, run_id=run_id)
        if job is None:
            return
        finish = partial(
            _finish_extraction,
            factory,
            workspace_id=workspace_id,
            run_id=run_id,
            claim_token=job.claim_token,
        )
        async with factory() as session:
            finish_read = partial(finish, read_session=session)
            run = await session.scalar(
                select(AgentRun).where(AgentRun.workspace_id == workspace_id, AgentRun.id == run_id)
            )
            if (
                run is None
                or run.status != "SUCCEEDED"
                or run.thread_id is None
                or not run.input_text
            ):
                await finish_read(status="SKIPPED")
                return
            version = await session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == workspace_id,
                    AgentVersion.id == run.agent_version_id,
                )
            )
            if version is None:
                await finish_read(status="SKIPPED")
                return
            spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace_id)
            extractor = getattr(spec, "memory_extractor", None)
            if (
                extractor is not None
                or hasattr(version, "resolved_spec_hash")
                or getattr(run, "resolved_spec_hash", None) is not None
            ):
                digest = canonical_json_hash(version.resolved_spec)
                if (
                    digest != getattr(version, "resolved_spec_hash", None)
                    or getattr(run, "resolved_spec_hash", None) not in (None, digest)
                    or getattr(
                        version, "spec_schema_version", version.resolved_spec["spec_schema_version"]
                    )
                    != version.resolved_spec["spec_schema_version"]
                ):
                    await finish_read(status="FAILED", failure_code="AGENT_VERSION_INTEGRITY_ERROR")
                    return
            if not spec.runtime.get("memory", {}).get("long_term_memory", False):
                await finish_read(status="SKIPPED")
                return
            memory_scope = spec.runtime["memory"].get("scope")
            private = memory_scope == "USER"
            owner_user_id = run.created_by if private else None
            shared_source = "" if private else shared_candidate_source(run.input_text)
            principal = PrincipalContext(
                request_id=request_id,
                trace_id=request_id,
                user_id=str(run.created_by),
            )
            context = await _authorized_memory_context(
                session, principal=principal, workspace_id=workspace_id
            )
            if context is None:
                await finish_read(status="SKIPPED", failure_code="AGENT_RUN_FORBIDDEN")
                return
            # Detach the values needed after the session closes; no ORM object
            # is used across the provider call or extraction write.
            agent_id = version.agent_id
            thread_id = run.thread_id
            input_text = run.input_text
            extraction_spec = extractor or spec
            model_plan = extraction_spec.model_plan

        async with factory() as session:
            persisted_job = await session.scalar(
                select(MemoryExtractionJob).where(
                    MemoryExtractionJob.workspace_id == workspace_id,
                    MemoryExtractionJob.agent_run_id == run_id,
                )
            )
            if (
                persisted_job is None
                or persisted_job.status != "RUNNING"
                or persisted_job.claim_token != job.claim_token
            ):
                return
            stored_payload = persisted_job.candidate_payload

        if stored_payload is None:
            if not private and not shared_source:
                await finish(status="SKIPPED")
                return
            request_input = input_text if private else shared_source
            existing_memories: tuple[SelectedMemory, ...] = ()
            if private and owner_user_id is not None:
                try:
                    existing_memories = await _conflict_store(factory, settings).select(
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        query=request_input,
                        limit=MAX_EXISTING_CONTEXT_MEMORIES,
                        owner_user_id=owner_user_id,
                    )
                except Exception:
                    logger.warning("memory_extraction_context_lookup_failed")
                    existing_memories = ()
            request = extraction_request(
                TurnForExtraction(
                    user_input=request_input,
                    existing_memories=existing_memories,
                ),
                private=owner_user_id is not None,
            )
            admitted = ContextBudgetPolicy(
                extraction_spec, ContextBudgetConfig.from_runtime(extraction_spec.runtime)
            ).admit(
                tuple(
                    ContextMessage(
                        message,
                        ContextCategory.SYSTEM_PROMPT
                        if message.role == "system"
                        else ContextCategory.CURRENT_USER_TASK,
                    )
                    for message in request.messages
                )
            )
            request = replace(request, messages=admitted.messages)
            # Re-read the caller's current access immediately before the model
            # send. A workspace role can be downgraded while the job is queued,
            # and a persisted payload must not be treated as authorization to
            # perform another provider call.
            async with factory() as authorization_session:
                current_context = await _authorized_memory_context(
                    authorization_session, principal=principal, workspace_id=workspace_id
                )
            if current_context is None:
                await finish(status="SKIPPED", failure_code="AGENT_RUN_FORBIDDEN")
                return
            if not private and AGENT_EDIT_PERMISSION not in current_context.permissions:
                await finish(status="SKIPPED", failure_code="AGENT_RUN_FORBIDDEN")
                return
            trace_sink = ProductionTraceSink()
            async with factory() as session:
                gateway = SqlAlchemyModelGateway(
                    session,
                    credential_cipher=ProviderCredentialCipher.from_settings(settings),
                    **worker_gateway_options(settings),
                    trace_sink=trace_sink,
                )
                prepared = await gateway.prepare_resolved(
                    current_context, model_plan, request, operation="generate"
                )

            renewal = None

            async def mark_handoff() -> None:
                nonlocal phase, renewal
                if renewal is not None or not await _mark_provider_handoff(
                    factory, workspace_id=workspace_id, run_id=run_id, claim_token=job.claim_token
                ):
                    raise RuntimeError("Memory extraction provider handoff is unavailable")
                phase = _ExtractionPhase.MODEL_CALL_POSSIBLE
                renewal = asyncio.create_task(
                    _renew_provider_claim(
                        factory,
                        workspace_id=workspace_id,
                        run_id=run_id,
                        claim_token=job.claim_token,
                    )
                )

            try:
                response = await prepared.generate_resolved(
                    current_context, model_plan, request, before_provider_attempt=mark_handoff
                )
            finally:
                if renewal is not None:
                    renewal.cancel()
                    await asyncio.gather(renewal, return_exceptions=True)
            phase = _ExtractionPhase.RESPONSE_RECEIVED
            memory_extraction_price(response)
            allowed_supersedes = {memory.id for memory in existing_memories} if private else set()
            candidates = parse_candidates(
                response,
                user_input=request_input,
                allowed_supersedes_ids=allowed_supersedes,
            )
            if private:
                payload = _serialize_private_candidates(candidates)
            else:
                candidates = tuple(
                    admit_shared_candidates(
                        candidates,
                        user_input=input_text,
                        can_share=AGENT_EDIT_PERMISSION in current_context.permissions,
                    )
                )
                payload = shared_candidate_payload(candidates)
            phase = _ExtractionPhase.CANDIDATES_READY
            async with factory() as session:
                persisted = await session.execute(
                    _update_claim(workspace_id, run_id, job.claim_token)
                    .where(MemoryExtractionJob.candidate_payload.is_(None))
                    .values(candidate_payload=payload)
                )
                await session.commit()
                if persisted.rowcount != 1:
                    # A stale claim may have been reconciled to UNKNOWN while
                    # the original HTTP request was still in flight.
                    # Its late response must not revive the terminal job or write.
                    return
                stored_payload = payload
        elif private:
            try:
                candidates = _deserialize_private_candidates(stored_payload, user_input=input_text)
            except ValueError:
                await finish(status="FAILED", failure_code="MEMORY_EXTRACTION_INVALID_PAYLOAD")
                return
            if not await _rewrite_candidate_payload(
                factory,
                workspace_id=workspace_id,
                run_id=run_id,
                claim_token=job.claim_token,
                payload=_serialize_private_candidates(candidates),
            ):
                return
        if private and not candidates:
            await finish(status="COMPLETED", empty=True)
            return
        # Persisted candidates are evidence of a response, never authorization
        # to write after the actor's membership was revoked during extraction.
        async with factory() as authorization_session:
            write_context = await _authorized_memory_context(
                authorization_session, principal=principal, workspace_id=workspace_id
            )
        if not private:
            can_share = (
                write_context is not None and AGENT_EDIT_PERMISSION in write_context.permissions
            )
            candidates = recover_shared_candidates(
                stored_payload,
                user_input=input_text,
                can_share=can_share,
            )
            if not await _rewrite_candidate_payload(
                factory,
                workspace_id=workspace_id,
                run_id=run_id,
                claim_token=job.claim_token,
                payload=shared_candidate_payload(candidates),
            ):
                return
            if not can_share:
                await finish(status="SKIPPED", failure_code="AGENT_RUN_FORBIDDEN")
                return
            if not shared_source:
                await finish(status="SKIPPED")
                return
            if not candidates:
                await finish(status="COMPLETED", empty=True)
                return
        elif write_context is None:
            await finish(status="SKIPPED", failure_code="AGENT_RUN_FORBIDDEN")
            return
        created = await SqlAlchemyMemoryStore(factory).record(
            workspace_id=workspace_id,
            agent_id=agent_id,
            thread_id=thread_id,
            source_run_id=run_id,
            candidates=candidates,
            owner_user_id=owner_user_id,
            extraction_claim_token=job.claim_token,
        )
        if await finish(status="COMPLETED"):
            logger.info(
                "memory_extraction_completed",
                extra={"proposed": len(candidates), "memories_created": len(created)},
            )
    except Exception:
        # Preserve the successful parent Run. Only persisted candidates may
        # resume deterministic recording; other failures are terminal and
        # must never be repaired by another model call. Local response stages
        # distinguish known-response processing/storage failure from a call
        # whose outcome is unknown. Process loss still reconciles conservatively.
        try:
            if job is None:
                # A claim with an uncertain commit is recovered by its current owner.
                logger.warning("memory_extraction_claim_failed")
                return
            async with factory() as failure_session:
                persisted = await failure_session.get(
                    MemoryExtractionJob,
                    {"workspace_id": workspace_id, "agent_run_id": run_id},
                )
                if persisted is not None and persisted.candidate_payload is not None:
                    final_status = "RUNNING"
                    failure_code = "MEMORY_EXTRACTION_RECORDING_PENDING"
                else:
                    final_status = "FAILED"
                    failure_code = {
                        _ExtractionPhase.PREPARING: "MEMORY_EXTRACTION_FAILED",
                        _ExtractionPhase.MODEL_CALL_POSSIBLE: "MEMORY_EXTRACTION_OUTCOME_UNKNOWN",
                        _ExtractionPhase.RESPONSE_RECEIVED: (
                            "MEMORY_EXTRACTION_RESPONSE_PROCESSING_FAILED"
                        ),
                        _ExtractionPhase.CANDIDATES_READY: (
                            "MEMORY_EXTRACTION_RESPONSE_PERSISTENCE_FAILED"
                        ),
                    }[phase]
            await finish(status=final_status, failure_code=failure_code)
        except Exception:
            logger.warning("memory_extraction_failure_bookkeeping_failed")
        logger.warning("memory_extraction_failed")


async def _reconcile_memory_jobs(factory, *, enqueue, now=None, limit=50, workspace_id=None):
    """Recover unsent intents or persisted candidates, never uncertain sends.

    Queue delivery is at least once. Updated timestamps bound repeat enqueues;
    extraction ownership and source-run contribution keys make delivery safe.
    """
    now = now or datetime.now(UTC)
    queued = []
    counts = {"unknown": 0, "enqueued": 0, "active": 0, "enqueue_failed": 0}
    async with factory() as session:
        statement = select(MemoryExtractionJob)
        if workspace_id is not None:
            statement = statement.where(MemoryExtractionJob.workspace_id == workspace_id)
        jobs = list(
            await session.scalars(
                statement.where(
                    MemoryExtractionJob.status.in_(("PENDING", "RUNNING")),
                    MemoryExtractionJob.updated_at <= now - MEMORY_RECONCILE_STALE_AFTER,
                )
                .order_by(MemoryExtractionJob.updated_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        for job in jobs:
            if not await _try_own_extraction(session, job.workspace_id, job.agent_run_id):
                counts["active"] += 1
                continue
            if _uncertain_send(job):
                job.status = "FAILED"
                job.failure_code = "MEMORY_EXTRACTION_OUTCOME_UNKNOWN"
                job.claimed_at = None
                job.completed_at = now
                counts["unknown"] += 1
            else:
                # Invalidate the former owner's token before enqueue. A paused
                # worker can still resume after its last renewal went stale.
                if job.candidate_payload is None:
                    job.status = "PENDING"
                    job.claim_token = None
                    job.provider_call_possible = None
                else:
                    job.claim_token = uuid4()
                job.claimed_at = None
                job.completed_at = None
                job.updated_at = now
                job.failure_code = (
                    "MEMORY_EXTRACTION_DISPATCH_PENDING"
                    if job.candidate_payload is None
                    else "MEMORY_EXTRACTION_RECORDING_PENDING"
                )
                queued.append((job.workspace_id, job.agent_run_id))
        await session.commit()
    if counts["unknown"]:
        memory_extraction_outcome("unknown", counts["unknown"])
    for workspace_id, run_id in queued:
        try:
            await enqueue(
                workspace_id=workspace_id, run_id=run_id, request_id=f"memory-reconcile-{run_id}"
            )
            counts["enqueued"] += 1
        except Exception:
            counts["enqueue_failed"] += 1
            logger.warning("memory_extraction_reconcile_enqueue_failed")
    return counts


async def _reconcile_memories(settings, *, session_factory=None):
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        return await _reconcile_memory_jobs(
            factory, enqueue=CeleryMemoryWriteQueue(celery_app).enqueue
        )
    finally:
        if engine is not None:
            await engine.dispose()


@celery_app.task(name="agenthub.reconcile_memories", ignore_result=True)
def reconcile_memories():
    settings = get_settings()
    return run_in_worker_runtime(
        lambda factory: _reconcile_memories(settings, session_factory=factory),
        settings=settings,
    )


__all__ = ["extract_run_memories", "reconcile_memories"]
