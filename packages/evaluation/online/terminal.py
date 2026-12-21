"""Observe committed thread runs without replaying the agent or retaining response text."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.sampling import is_included
from packages.evaluation.online.scoring import REFERENCE_BASED_SCORERS, valid_number
from packages.evaluation.online.service import OnlineEvaluationService
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.model_gateway.pilot_budget_models import SupportPilotBudget

ONLINE_TASK = "agenthub.observe_terminal_run"
DEFAULTS = ("empty_output", "run_failure", "possible_secret", "latency")
ALLOWED = REFERENCE_BASED_SCORERS.union(DEFAULTS, {"refusal", "safety_violation"})
WINDOW = 20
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


def scorer_ids(config: dict) -> list[str]:
    if not config:
        return list(DEFAULTS)
    ids = config.get("scorer_ids", config.get("ids"))
    if isinstance(ids, list):
        return sorted(ALLOWED.intersection(x for x in ids if isinstance(x, str)))
    return sorted(k for k in ALLOWED if k in config and config[k] is not False)


def observation(run, output_prefix: str | None) -> dict[str, Any]:
    successful = run.status == "SUCCEEDED"
    output = output_prefix or ""
    truncated = len(output) > 16384
    return {
        "run_failure": run.status == "FAILED" if run.status != "CANCELLED" else None,
        "empty_output": not output.strip() if successful and not truncated else None,
        "possible_secret": True
        if _SECRET.search(output)
        else (False if successful and not truncated else None),
        "latency_ms": (run.completed_at - run.started_at).total_seconds() * 1000,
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


async def observe(session: AsyncSession, workspace_id: UUID, run_id: UUID) -> None:
    run = (
        await session.execute(
            select(
                AgentRun.thread_id,
                AgentRun.status,
                AgentRun.started_at,
                AgentRun.completed_at,
            ).where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id == run_id,
                AgentRun.thread_id.is_not(None),
                AgentRun.completed_at.is_not(None),
                AgentRun.status.in_(("SUCCEEDED", "FAILED", "CANCELLED")),
                # Recheck exclusions on delivery, including replays and cancellation
                # requests whose caller context may differ from the original run.
                ~select(SupportPilotBudget.workspace_id)
                .where(SupportPilotBudget.workspace_id == workspace_id)
                .exists(),
                ~select(EvaluationRunBinding.id)
                .where(
                    EvaluationRunBinding.workspace_id == workspace_id,
                    EvaluationRunBinding.agent_run_id == run_id,
                )
                .exists(),
            )
        )
    ).one_or_none()
    if run is None:
        return
    policies = await session.scalars(
        select(Policy)
        .where(
            Policy.workspace_id == workspace_id,
            Policy.status == "PUBLISHED",
            Policy.created_at <= run.completed_at,
            Policy.sample_rate_bps.between(1, 10000),
        )
        .order_by(Policy.id)
    )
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
                        AgentRun.workspace_id == workspace_id, AgentRun.id == run_id
                    )
                )
                or ""
            )
        history = list(
            await session.scalars(
                select(Sample)
                .where(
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
