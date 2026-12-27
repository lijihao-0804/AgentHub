"""Observe committed thread runs without replaying the agent or retaining response text."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import BoundedSemaphore
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun, RunStep
from packages.evaluation.models import EvaluationExperimentCaseResult, InteractiveEpisodeTurn
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.sampling import is_included
from packages.evaluation.online.scoring import DEFAULTS, scorer_ids, valid_number
from packages.evaluation.online.service import OnlineEvaluationService
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest

ONLINE_TASK = "agenthub.observe_terminal_run"
WINDOW = 20
_FINAL_STATUSES = ("SUCCEEDED", "FAILED", "CANCELLED")
_SECRET = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,})", re.I)
_logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="online-eval")
_slots = BoundedSemaphore(128)


def enqueue_terminal(broker, workspace_id: UUID, run_id: UUID) -> bool:
    """Best-effort post-commit hook. Never await transport on the serving loop."""

    def send() -> None:
        try:
            broker.send_task(
                ONLINE_TASK, args=[str(workspace_id), str(run_id)], ignore_result=True, retry=False
            )
        except Exception:
            _logger.warning("Online evaluation dispatch failed")
        finally:
            _slots.release()

    if not _slots.acquire(blocking=False):
        _logger.warning("Online evaluation dispatch saturated")
        return False
    try:
        _pool.submit(send)
    except RuntimeError:
        _slots.release()
        return False
    return True


def observation(run, output_prefix: str | None) -> dict[str, Any]:
    successful = run.status == "SUCCEEDED"
    output = output_prefix or ""
    truncated = len(output) > 16384
    return {
        "run_failure": run.status == "FAILED"
        if run.status not in {"CANCELLED", "NEEDS_ATTENTION"}
        else None,
        "empty_output": not output.strip() if successful and not truncated else None,
        "possible_secret": True
        if _SECRET.search(output)
        else (False if successful and not truncated else None),
        "latency_ms": (run.completed_at - run.started_at).total_seconds() * 1000
        if run.started_at is not None and run.completed_at is not None
        else None,
    }


def drift_alerts(current: Sample, history: list[Sample]) -> list[str]:
    """Two adjacent windows of distinct threads. Suppress repeats for ten samples."""
    seen = set()
    windows = []
    for row in [current, *history]:
        if row.thread_id and row.thread_id not in seen:
            windows.append(row.scores)
            seen.add(row.thread_id)
        if len(windows) == WINDOW * 2:
            break
    cooldown = {code for row in history[:10] for code in row.scores.get("_alerts", [])}
    alerts = []
    for key in DEFAULTS:
        if key not in current.scores:
            continue
        if key == "possible_secret" and current.scores[key].get("value") == 1:
            alerts.append("POSSIBLE_SECRET")
        if len(windows) < WINDOW * 2:
            continue

        def values(rows, metric=key):
            return [
                entry["value"]
                for row in rows
                if (entry := row.get(metric, {})).get("status") == "AVAILABLE"
                and valid_number(entry.get("value"))
            ]

        recent, prior = values(windows[:WINDOW]), values(windows[WINDOW:])
        if len(prior) - len(recent) >= WINDOW // 4:
            alerts.append(key.upper() + "_COVERAGE_DROP")
        if min(len(prior), len(recent)) < WINDOW * 0.8:
            continue
        baseline = sum(prior) / len(prior)
        delta = sum(recent) / len(recent) - baseline
        threshold = max(500, baseline * 0.5) if key == "latency" else 0.2
        if delta >= threshold:
            alerts.append(key.upper() + "_DRIFT")
    return [code for code in alerts if code not in cooldown]


def _eligible_runs(workspace_id: UUID, *, include_attention: bool = False):
    return (
        *_candidates(workspace_id, include_attention=include_attention),
        *_outside_coach(workspace_id),
    )


def _candidates(workspace_id: UUID, *, include_attention: bool = False):
    statuses = (*_FINAL_STATUSES, "NEEDS_ATTENTION") if include_attention else _FINAL_STATUSES
    return (
        *_production_origin(workspace_id),
        AgentRun.thread_id.is_not(None),
        AgentRun.completed_at.is_not(None),
        AgentRun.status.in_(statuses),
    )


def public_origin(workspace_id: UUID):
    """Require ordinary traffic even for historical samples and redeliveries."""
    return (*_production_origin(workspace_id), *_outside_coach(workspace_id))


def _outside_coach(workspace_id: UUID):
    return (
        # Revocation retains the reservation. Neither active nor revoked
        # Coach traffic is eligible, including partially restored records.
        *(
            ~select(source.thread_id)
            .where(source.workspace_id == workspace_id, source.thread_id == AgentRun.thread_id)
            .exists()
            for source in (CoachBinding, CoachRequest)
        ),
        ~select(RunStep.agent_run_id)
        .where(
            RunStep.workspace_id == workspace_id,
            RunStep.agent_run_id == AgentRun.id,
            RunStep.coach_view.is_not(None),
        )
        .exists(),
    )


def _production_origin(workspace_id: UUID):
    return (
        AgentRun.workspace_id == workspace_id,
        AgentRun.is_evaluation.is_(False),
        # Recheck exclusions on delivery, including replays and cancellation
        # requests whose caller context may differ from the original run.
        ~select(SupportPilotBudget.workspace_id)
        .where(SupportPilotBudget.workspace_id == workspace_id)
        .exists(),
        # Historical runs may predate bindings. Any surviving case or turn
        # link is sufficient to deny observation, even if links disagree.
        *(
            ~select(source.agent_run_id)
            .where(source.workspace_id == workspace_id, source.agent_run_id == AgentRun.id)
            .exists()
            for source in (
                EvaluationRunBinding,
                EvaluationExperimentCaseResult,
                InteractiveEpisodeTurn,
            )
        ),
        # A binding can disappear before the case is linked. Match the
        # persisted PREPARE marker used by restore_run_origin, never caller data.
        ~select(RunStep.agent_run_id)
        .where(
            RunStep.workspace_id == workspace_id,
            RunStep.agent_run_id == AgentRun.id,
            RunStep.kind == "PREPARE",
            RunStep.safe_metadata["evaluation"].as_boolean().is_(True),
        )
        .exists(),
    )


def _active_policies(workspace_id: UUID, completed_at):
    return (
        Policy.workspace_id == workspace_id,
        Policy.status == "PUBLISHED",
        Policy.published_at <= completed_at,
        Policy.sample_rate_bps.between(1, 10000),
    )


Cursor = tuple[datetime, UUID, UUID]


async def reconcile(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    after: Cursor | None = None,
    limit: int = 100,
) -> Cursor | None:
    """Repair one page of recent terminal runs in a dedicated workspace session.

    Continue with the returned (started_at, run, policy) key until None, then restart on
    the next sweep. Excluded buckets never need a persisted sample or offset.
    Each observation commits independently so a replay can skip finished work.
    """
    if not 1 <= limit <= 100:
        raise ValueError("Invalid online reconciliation page size")
    # Descend the workspace/start/id index so new arrivals cannot move the tail.
    keys = (AgentRun.started_at, AgentRun.id, Policy.id)
    query = (
        select(*keys, AgentRun.thread_id, Policy.salt, Policy.sample_rate_bps)
        .join(Policy, Policy.workspace_id == AgentRun.workspace_id)
        .where(
            *_eligible_runs(workspace_id),
            *_active_policies(workspace_id, AgentRun.completed_at),
            AgentRun.completed_at >= func.now() - timedelta(days=1),
            AgentRun.completed_at <= func.now(),
            ~select(Sample.id)
            .where(
                Sample.workspace_id == workspace_id,
                Sample.policy_id == Policy.id,
                Sample.source_run_id == AgentRun.id,
                Sample.state == "SCORED",
            )
            .exists(),
        )
        .order_by(*(key.desc() for key in keys))
        .limit(limit + 1)
    )
    if after is not None:
        # Keep a run-only bound usable by the index before joining policies.
        query = query.where(tuple_(*keys[:2]) <= after[:2], tuple_(*keys) < after)
    rows = (await session.execute(query)).all()
    for _, run_id, policy_id, thread_id, salt, rate in rows[:limit]:
        # Low-rate policies skip entire pages without per-run queries or writes.
        if is_included(
            salt=salt, workspace_id=str(workspace_id), thread_id=str(thread_id), rate_bps=rate
        ):
            await observe(session, workspace_id, run_id, policy_id=policy_id)
    if len(rows) > limit:
        last = rows[limit - 1]
        return last[0], last[1], last[2]
    return None


async def observe(
    session: AsyncSession, workspace_id: UUID, run_id: UUID, *, policy_id: UUID | None = None
) -> None:
    run = (
        await session.execute(
            select(
                AgentRun.thread_id,
                AgentRun.status,
                AgentRun.started_at,
                AgentRun.completed_at,
            ).where(
                *_candidates(workspace_id),
                AgentRun.id == run_id,
            )
        )
    ).one_or_none()
    if run is None or run.status not in _FINAL_STATUSES:
        return
    # Gate policy selection before recording a sample or reading output.
    query = select(Policy).where(
        *_active_policies(workspace_id, run.completed_at),
        select(AgentRun.id)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.id == run_id,
            AgentRun.thread_id == run.thread_id,
            *_outside_coach(workspace_id),
        )
        .exists(),
    )
    if policy_id is not None:
        query = query.where(Policy.id == policy_id)
    policies = await session.scalars(query.order_by(Policy.id))
    service = OnlineEvaluationService(session)
    thread = str(run.thread_id)
    notifications = []
    output = None
    for policy in policies:
        ids = scorer_ids(policy.scorers)
        if not ids or not is_included(
            salt=policy.salt,
            workspace_id=str(workspace_id),
            thread_id=thread,
            rate_bps=policy.sample_rate_bps,
        ):
            continue
        sample = await service.record_sample(
            workspace_id=workspace_id, policy_id=policy.id, source_run_id=run_id, thread_id=thread
        )
        if sample.state == "SCORED" or not sample.included:
            continue
        if output is None and {"empty_output", "possible_secret"}.intersection(ids):
            output = (
                await session.scalar(
                    select(func.left(AgentRun.final_output, 16385)).where(
                        *_eligible_runs(workspace_id), AgentRun.id == run_id
                    )
                )
                or ""
            )
        history = list(
            await session.scalars(
                select(Sample)
                .join(AgentRun, AgentRun.id == Sample.source_run_id)
                .where(
                    *_eligible_runs(workspace_id),
                    Sample.workspace_id == workspace_id,
                    Sample.policy_id == policy.id,
                    Sample.included.is_(True),
                    Sample.state == "SCORED",
                )
                .order_by(Sample.created_at.desc(), Sample.id.desc())
                .limit(200)
            )
        )
        await service.process_sample(
            workspace_id=workspace_id,
            sample_id=sample.id,
            observation=observation(run, output),
            scorer_ids=ids,
        )
        alerts = drift_alerts(sample, history)
        if alerts:
            sample.scores = {**sample.scores, "_alerts": alerts}
            notifications.append((policy.id, sample.id, alerts))
    await session.commit()
    for policy_id, sample_id, codes in notifications:
        _logger.warning(
            "Online evaluation alert policy=%s sample=%s codes=%s", policy_id, sample_id, codes
        )
