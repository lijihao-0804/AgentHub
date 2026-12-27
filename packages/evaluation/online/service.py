"""Online evaluation observe-first service (V2-6, D08)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online.models import EvaluationOnlinePolicy, EvaluationOnlineSample
from packages.evaluation.online.sampling import inclusion_bucket, is_included
from packages.evaluation.online.scoring import score_online_observation
from packages.evaluation.online.scoring import scorer_ids as resolve_scorers


def _validate_publication(config: dict[str, Any]) -> None:
    if not resolve_scorers(config):
        raise AgentHubError(
            "ONLINE_POLICY_INVALID_SCORERS", "Select at least one supported online scorer.", 422
        )


class OnlineEvaluationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_policy(
        self,
        *,
        workspace_id: UUID,
        created_by: UUID,
        name: str,
        sample_rate_bps: int,
        salt: str,
        scorers: dict[str, Any] | None = None,
        status: str = "DRAFT",
    ) -> EvaluationOnlinePolicy:
        published_at = None
        if status == "PUBLISHED":
            _validate_publication(scorers or {})
            published_at = await self._session.scalar(select(func.clock_timestamp()))
        policy = EvaluationOnlinePolicy(
            workspace_id=workspace_id,
            name=name,
            sample_rate_bps=sample_rate_bps,
            salt=salt,
            scorers=scorers or {},
            status=status,
            published_at=published_at,
            created_by=created_by,
        )
        self._session.add(policy)
        await self._session.flush()
        return policy

    async def publish_policy(
        self, *, workspace_id: UUID, policy_id: UUID
    ) -> EvaluationOnlinePolicy:
        policy = await self._session.scalar(
            select(EvaluationOnlinePolicy)
            .where(
                EvaluationOnlinePolicy.workspace_id == workspace_id,
                EvaluationOnlinePolicy.id == policy_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if policy is None:
            raise AgentHubError("ONLINE_POLICY_NOT_FOUND", "The online policy was not found.", 404)
        if policy.status == "PUBLISHED":
            return policy
        _validate_publication(policy.scorers)
        policy.status = "PUBLISHED"
        # now() is the transaction start, potentially before a wait for the row lock.
        policy.published_at = await self._session.scalar(select(func.clock_timestamp()))
        await self._session.flush()
        return policy

    async def record_sample(
        self,
        *,
        workspace_id: UUID,
        policy_id: UUID,
        source_run_id: UUID,
        thread_id: str,
    ) -> EvaluationOnlineSample:
        policy = await self._session.scalar(
            select(EvaluationOnlinePolicy).where(
                EvaluationOnlinePolicy.workspace_id == workspace_id,
                EvaluationOnlinePolicy.id == policy_id,
            )
        )
        if policy is None:
            raise ValueError("ONLINE_POLICY_NOT_FOUND")
        included = is_included(
            salt=policy.salt,
            workspace_id=str(workspace_id),
            thread_id=thread_id,
            rate_bps=policy.sample_rate_bps,
        )
        # Only competing deliveries for the same run and policy should wait.
        statement = insert(EvaluationOnlineSample).values(
            workspace_id=workspace_id,
            policy_id=policy_id,
            source_run_id=source_run_id,
            thread_id=thread_id,
            included=included,
            inclusion_bucket=inclusion_bucket(
                salt=policy.salt, workspace_id=str(workspace_id), thread_id=thread_id
            ),
            state="SAMPLED",
        )
        await self._session.execute(
            statement.on_conflict_do_nothing(constraint="uq_eval_online_samples_run")
        )
        # Use a separate statement for a fresh READ COMMITTED snapshot after a
        # concurrent insert. Hold this sample lock through scoring and alerting.
        sample = await self._session.scalar(
            select(EvaluationOnlineSample)
            .where(
                EvaluationOnlineSample.workspace_id == workspace_id,
                EvaluationOnlineSample.policy_id == policy_id,
                EvaluationOnlineSample.source_run_id == source_run_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if sample is None:
            raise ValueError("ONLINE_SAMPLE_NOT_FOUND")
        return sample

    async def process_sample(
        self,
        *,
        workspace_id: UUID,
        sample_id: UUID,
        observation: dict[str, Any],
        scorer_ids: list[str],
    ) -> EvaluationOnlineSample:
        """Idempotent outbox step: score a sampled run once (replays are no-ops)."""
        sample = await self._session.scalar(
            select(EvaluationOnlineSample)
            .where(
                EvaluationOnlineSample.workspace_id == workspace_id,
                EvaluationOnlineSample.id == sample_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if sample is None:
            raise ValueError("ONLINE_SAMPLE_NOT_FOUND")
        if sample.state == "SCORED":
            return sample
        policy = await self._session.scalar(
            select(EvaluationOnlinePolicy).where(
                EvaluationOnlinePolicy.workspace_id == workspace_id,
                EvaluationOnlinePolicy.id == sample.policy_id,
            )
        )
        if policy is None:
            raise AgentHubError("ONLINE_POLICY_NOT_FOUND", "The online policy was not found.", 404)
        if policy.status != "PUBLISHED":
            raise AgentHubError(
                "ONLINE_POLICY_NOT_ENABLED",
                "Online scoring requires a PUBLISHED policy.",
                409,
            )
        if not sample.included:
            raise AgentHubError(
                "ONLINE_SAMPLE_NOT_INCLUDED",
                "Online scoring requires a sampled-in run.",
                409,
            )
        sample.scores = score_online_observation(observation, scorer_ids)
        sample.state = "SCORED"
        await self._session.flush()
        return sample
