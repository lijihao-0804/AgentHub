"""Durable Wiki jobs: lease fencing, member reauthorization and broker reconciliation."""

import asyncio
from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import load_only

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_gateway_options
from packages.control_plane.services import TenantService
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.model_gateway.errors import (
    ModelGatewayError,
    ModelGatewayErrorCode,
    ProviderRejection,
)
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.public_errors import public_model_error
from packages.wiki.contracts import thaw_plan
from packages.wiki.models import WikiCompilation
from packages.wiki.service import (
    DISPATCH_PENDING,
    MAX_ATTEMPTS,
    WikiService,
    claim_job,
    execute_job,
    fail,
    renew_job,
    require,
)

RECONCILE_SECONDS = 60
RENEW_SECONDS = 45
_RETRYABLE = {
    "RATE_LIMITED",
    "WORKSPACE_QUOTA_UNAVAILABLE",
    "MODEL_RATE_LIMITED",
    "MODEL_PROVIDER_UNAVAILABLE",
    "WIKI_DATABASE_UNAVAILABLE",
}


async def _dispatch_state(factory, job_id, token, *, pending):
    # A lost worker after a physical send must not cause Beat to bill it again.
    async with factory() as session:
        changed = await session.execute(
            update(WikiCompilation)
            .where(
                WikiCompilation.id == job_id,
                WikiCompilation.status == "PROCESSING",
                WikiCompilation.lease_token == token,
                WikiCompilation.lease_expires_at > func.now(),
            )
            .values(error_code=DISPATCH_PENDING if pending else None)
        )
        if changed.rowcount != 1:
            fail("WIKI_LEASE_LOST", "The compilation lease is no longer owned.")
        await session.commit()


async def _record_failure(factory, job_id, token, error):
    if isinstance(error, (OperationalError, PoolTimeout)):
        code = "WIKI_DATABASE_UNAVAILABLE"
    elif isinstance(error, (AgentHubError, ModelGatewayError)):
        code = str(error.code)[:64]
    else:
        code = "WIKI_COMPILATION_FAILED"
    async with factory() as session:
        row = await session.scalar(
            select(WikiCompilation)
            .where(
                WikiCompilation.id == job_id,
                WikiCompilation.status == "PROCESSING",
                WikiCompilation.lease_token == token,
                WikiCompilation.lease_expires_at > func.now(),
            )
            .with_for_update()
        )
        if row is None:
            return "stale"
        if row.error_code == DISPATCH_PENDING:
            code = "UNKNOWN_OUTCOME"
        retry = code in _RETRYABLE and row.attempt_count < MAX_ATTEMPTS
        row.status = "PENDING" if retry else "FAILED"
        row.lease_token = None
        row.error_code = code
        row.lease_expires_at = None
        if retry:
            delay = RECONCILE_SECONDS * 2 ** (row.attempt_count - 1)
            row.lease_expires_at = datetime.now(UTC) + timedelta(seconds=delay)
        row.telemetry = {
            **(row.telemetry or {}),
            "usage_status": "UNKNOWN",
            "cost_status": "UNKNOWN",
            "reason": "compilation_failed_before_complete_accounting",
        }
        await session.commit()
        return "retrying" if retry else "failed"


async def run_wiki_job(job_id, *, settings=None, session_factory=None):
    from packages.wiki.compiler import GatewayWikiCompiler, compiler_manifest_hash

    app_settings = settings or get_settings()
    engine = None
    if session_factory is None:
        engine, factory = create_database(app_settings.database_url)
    else:
        factory = session_factory
    renewal = work = None
    claim = None
    try:
        async with factory() as session:
            claim = await claim_job(session, UUID(job_id))
            if claim is None:
                return "not_claimed"
            token = claim.lease_token
            access = await TenantService().get_workspace_access(
                session,
                principal=PrincipalContext(
                    request_id=f"wiki:{job_id}",
                    trace_id=f"wiki:{job_id}",
                    user_id=claim.requested_by,
                ),
                workspace_id=claim.workspace_id,
            )
            context = access.context
            plan = thaw_plan(claim.compiler_spec["plan"])
            review_plan = thaw_plan(
                claim.compiler_spec.get("review_plan", claim.compiler_spec["plan"])
            )
            if claim.compiler_spec.get("manifest_hash") != compiler_manifest_hash():
                fail("WIKI_COMPILER_VERSION_UNAVAILABLE", "The frozen compiler is unavailable.")
            if (
                claim.compiler_spec.get("review_manifest")
                and claim.compiler_spec.get("review_mode", "MODEL") == "MODEL"
            ):
                from packages.core.canonical.json_hash import canonical_json_hash
                from packages.wiki.conflict_review import review_manifest

                if claim.compiler_spec["review_manifest_hash"] != canonical_json_hash(
                    review_manifest()
                ):
                    fail(
                        "WIKI_REVIEW_VERSION_UNAVAILABLE",
                        "The frozen conflict review is unavailable.",
                    )

        async def keep_lease():
            while True:
                await asyncio.sleep(RENEW_SECONDS)
                try:
                    async with factory() as session:
                        if not await renew_job(session, claim.id, token):
                            return
                except Exception:
                    # The owner below stops work even when renewal is inconclusive.
                    return

        renewal = asyncio.create_task(keep_lease())

        class ScopedGateway:
            async def generate_resolved(self, context, plan, request):
                try:
                    return await self._generate(context, plan, request)
                except (OperationalError, PoolTimeout):
                    # _record_failure also checks the durable dispatch marker.
                    fail("WIKI_DATABASE_UNAVAILABLE", "Wiki storage is unavailable.", 503)

            async def _generate(self, context, plan, request):
                async with factory() as session:
                    current = await TenantService().get_workspace_access(
                        session,
                        principal=context.organization.principal,
                        workspace_id=UUID(context.workspace_id),
                    )
                    require(current.context, "knowledge_edit")
                    await WikiService().sources(session, current.context, claim, share_lock=True)
                    for profile in plan.chain:
                        credential = await session.scalar(
                            select(ProviderCredential).where(
                                ProviderCredential.workspace_id == UUID(context.workspace_id),
                                ProviderCredential.id == profile.provider_credential_id,
                            )
                        )
                        routes = {
                            **claim.compiler_spec["provider_routes"],
                            **claim.compiler_spec.get("review_provider_routes", {}),
                        }
                        key = str(profile.provider_credential_id)
                        if (
                            credential is None
                            or key not in routes
                            or credential.base_url != routes[key]
                        ):
                            fail("WIKI_MODEL_ROUTE_CHANGED", "The frozen model route changed.")
                    if not await renew_job(session, claim.id, token):
                        fail("WIKI_LEASE_LOST", "The compilation lease is no longer owned.")
                    # Resolve/decrypt in a short transaction; no DB connection spans LLM latency.
                    gateway = SqlAlchemyModelGateway(
                        session, **worker_gateway_options(app_settings)
                    )
                    prepared = await gateway.prepare_resolved(
                        context, plan, request, operation="generate"
                    )

                async def before_attempt():
                    if renewal.done():
                        fail("WIKI_LEASE_LOST", "The compilation lease is no longer owned.")
                    await _dispatch_state(factory, claim.id, token, pending=True)

                try:
                    response = await prepared.generate_resolved(
                        context, plan, request, before_provider_attempt=before_attempt
                    )
                except ModelGatewayError as error:
                    # A confirmed provider refusal can safely release the marker.
                    # Transport ambiguity leaves it in place for reconciliation.
                    if isinstance(error, ProviderRejection) or error.code in {
                        ModelGatewayErrorCode.MODEL_RATE_LIMITED,
                        ModelGatewayErrorCode.MODEL_AUTH_FAILED,
                        ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED,
                    }:
                        await _dispatch_state(factory, claim.id, token, pending=False)
                    raise public_model_error(error) from None
                await _dispatch_state(factory, claim.id, token, pending=False)
                return response

        compiler = GatewayWikiCompiler(
            ScopedGateway(),
            plan,
            output_mode=claim.compiler_spec["output_mode"],
            review_plan=review_plan,
        )
        work = asyncio.create_task(execute_job(factory, context, claim.id, token, compiler))
        done, _ = await asyncio.wait((work, renewal), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        # Do not install output or initiate another call after losing renewal.
        # Expired dispatch markers are terminalized by the reconciler.
        return "stale"
    except Exception as error:
        if claim is not None:
            return await _record_failure(factory, claim.id, token, error)
        return "failed"
    finally:
        tasks = [task for task in (work, renewal) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if engine is not None:
            await engine.dispose()


@celery_app.task(name="agenthub.compile_wiki")
def compile_wiki(job_id):
    settings = get_settings()
    return run_in_worker_runtime(
        lambda factory: run_wiki_job(job_id, settings=settings, session_factory=factory),
        settings=settings,
    )


def _due_jobs(now):
    cutoff = now - timedelta(seconds=RECONCILE_SECONDS)
    return (
        select(WikiCompilation)
        .options(
            load_only(
                WikiCompilation.id,
                WikiCompilation.attempt_count,
                WikiCompilation.error_code,
                WikiCompilation.telemetry,
            )
        )
        .where(
            or_(
                (WikiCompilation.status == "PENDING")
                & (WikiCompilation.created_at <= cutoff)
                & (
                    WikiCompilation.lease_expires_at.is_(None)
                    | (WikiCompilation.lease_expires_at <= now)
                ),
                (WikiCompilation.status == "PROCESSING")
                & (WikiCompilation.lease_expires_at <= cutoff),
            ),
            func.coalesce(WikiCompilation.telemetry["reconcile_after"].as_integer(), 0)
            <= int(now.timestamp()),
        )
        .order_by(WikiCompilation.created_at, WikiCompilation.id)
        .limit(100)
        .with_for_update(skip_locked=True)
    )


async def reconcile(*, settings=None, session_factory=None):
    app_settings = settings or get_settings()
    engine = None
    if session_factory is None:
        engine, factory = create_database(app_settings.database_url)
    else:
        factory = session_factory
    try:
        ids = []
        async with factory() as session:
            now = datetime.now(UTC)
            for row in await session.scalars(_due_jobs(now)):
                row.lease_token = None
                row.lease_expires_at = None
                if row.error_code in {DISPATCH_PENDING, "UNKNOWN_OUTCOME"}:
                    row.status, row.error_code = "FAILED", "UNKNOWN_OUTCOME"
                elif row.attempt_count >= MAX_ATTEMPTS:
                    row.status, row.error_code = "FAILED", "WIKI_MAX_ATTEMPTS"
                else:
                    row.status = "PENDING"
                    # Persist the cooldown under the row lock. A lost publish
                    # becomes eligible again after the broker message expires.
                    row.telemetry = {
                        **(row.telemetry or {}),
                        "reconcile_after": ceil(now.timestamp()) + RECONCILE_SECONDS,
                    }
                    ids.append(row.id)
            await session.commit()
        dispatched = 0
        for job_id in ids:
            try:
                compile_wiki.apply_async(args=(str(job_id),), expires=RECONCILE_SECONDS)
                dispatched += 1
            except Exception:
                break
        return dispatched
    finally:
        if engine is not None:
            await engine.dispose()


@celery_app.task(name="agenthub.reconcile_wiki", expires=RECONCILE_SECONDS)
def reconcile_wiki():
    settings = get_settings()
    return run_in_worker_runtime(
        lambda factory: reconcile(settings=settings, session_factory=factory),
        settings=settings,
    )
