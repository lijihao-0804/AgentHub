"""Exercise an opt-in release against real PostgreSQL and deterministic model calls."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.release import AgentReleaseService
from packages.agent_runtime.runtime import AgentRunService
from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationDatasetItem
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner, PreparedCaseExecution
from packages.evaluation.service import EvaluationDatasetService
from packages.evaluation.thread_adapter import ThreadProtection
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.threads.service import ThreadService
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_m4c_agent_runtime import RecordingAdapter, _seed
from tests.integration.test_m7b_experiments import _item
from tests.integration.test_m7ef_ablation_release_gate import (
    _CountingDriver,
    _release_run,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    db_factory as db_factory,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    migrated_database as migrated_database,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    pytestmark as pytestmark,
)


class _VerifiedCountingDriver(_CountingDriver):
    def __init__(self, factory):
        self.factory = factory

    async def prepare(self, *, run, variant, item, case_identity):
        async def execute():
            async with self.factory.begin() as session:
                await EvidenceService(session).record_fact(
                    workspace_id=run.workspace_id,
                    experiment_run_id=run.id,
                    case_result_id=case_identity.case_id,
                    kind="MODEL_ATTEMPT",
                    payload_safe_json={
                        "actor_role": "AGENT", "inference_origin": "MOCK", "status": "OK"
                    },
                    dedup_key=f"verified-activation-fixture:{case_identity.case_id}",
                    trust_domain="MODEL_GATEWAY",
                )
            return await self.execute(None, run=run, variant=variant, item=item)

        return PreparedCaseExecution(agent_run_id=None, execute=execute)


@pytest.mark.asyncio
async def test_support_release_preserves_history_and_switches_both_submission_paths(
    db_factory,
) -> None:
    settings = Settings(testing=True, run_execution_in_worker=False)
    adapter = RecordingAdapter()
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter=adapter),
        **run_policies(),
    )
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = runtime
    gate = EvaluationReleaseGateService()

    async with db_factory() as session:
        base = await _seed(session, label=f"agent-release-{uuid4().hex}")
        outsider = await _seed(session, label=f"release-outsider-{uuid4().hex}")
        before = base["version"]
        context = base["context"].model_copy(
            update={"permissions": base["context"].permissions | {MANAGE_RELEASE}}
        )
        policy = await gate.create_policy(
            session,
            context=context,
            name=f"pilot-{uuid4()}",
            description=None,
            policy_json={"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]},
        )
    prefix = f"/api/v1/workspaces/{base['workspace_id']}"
    agents = f"{prefix}/agents/{before.agent_id}"
    release = f"{agents}/release"
    async with _client(app, outsider["user"].id, settings) as outside:
        denied = await outside.post(f"{release}/enable", json={"policy_id": str(policy.id)})
        assert denied.status_code in {403, 404}
        outside_prefix = f"/api/v1/workspaces/{outsider['workspace_id']}"
        outside_agent = f"{outside_prefix}/agents/{outsider['version'].agent_id}"
        ungated_publication = await outside.post(f"{outside_agent}/publish")
        assert ungated_publication.status_code == 200, ungated_publication.text
        ungated_thread = await outside.post(
            f"{outside_agent}/threads", json={"kind": "support", "title": "Ungated control"}
        )
        assert ungated_thread.status_code == 201, ungated_thread.text
        ungated_turn = await outside.post(
            f"{outside_prefix}/threads/{ungated_thread.json()['id']}/turns",
            json={"input_text": "Check the ungated version.", "client_token": "ungated"},
        )
        assert ungated_turn.status_code == 201, ungated_turn.text
        assert (
            ungated_turn.json()["agent_version_id"]
            == ungated_publication.json()["agent_version_id"]
        )
    async with _client(app, base["user"].id, settings) as client:
        state = await client.get(release)
        assert state.status_code == 200, state.text
        assert state.json()["active_version_id"] is None
        enabled = await client.post(f"{release}/enable", json={"policy_id": str(policy.id)})
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["active_version_id"] == str(before.id)
        draft = await client.patch(
            agents,
            json={
                "system_prompt": "Answer from confirmed synthetic support records.",
                "prompt_version": 2,
            },
        )
        assert draft.status_code == 200, draft.text
        publication = await client.post(f"{agents}/publish")
        assert publication.status_code == 200, publication.text
        published_id = UUID(publication.json()["agent_version_id"])

        async with db_factory() as session:
            published = await session.get(AgentVersion, published_id)
            assert published is not None and published.version_number == 2
            run, baseline, candidate, context = await _release_run(
                session,
                base,
                published_candidate=published,
            )
        explicit = await runtime.run(
            context, agent_version_id=published_id, input_text="Candidate."
        )
        assert explicit.agent_version_id == published_id

        thread = await client.post(
            f"{agents}/threads", json={"kind": "support", "title": "Synthetic support pilot"}
        )
        assert thread.status_code == 201, thread.text
        thread_id = UUID(thread.json()["id"])
        turns = f"{prefix}/threads/{thread_id}/turns"
        payload = {"input_text": "Check synthetic support status", "client_token": "before"}
        first = await client.post(turns, json=payload)
        assert first.status_code == 201, first.text
        assert first.json()["agent_version_id"] == str(before.id)
        run_id = first.json()["run_id"]
        feedback = await client.post(
            f"{prefix}/runs/{run_id}/feedback",
            json={
                "client_key": "pilot-correction",
                "rating": -1,
                "category": "FACTUAL",
                "corrected_answer": "Ask for the synthetic case reference before giving a status.",
            },
        )
        assert feedback.status_code == 201, feedback.text
        feedback_id = feedback.json()["id"]
        feedback_path = f"{prefix}/feedback/{feedback_id}"
        reviewed = await client.post(
            f"{feedback_path}/review",
            json={"decision": "APPROVED", "expected_version": feedback.json()["review_version"]},
        )
        assert reviewed.status_code == 200, reviewed.text
        async with db_factory() as session:
            datasets = EvaluationDatasetService()
            dev = await datasets.create_dataset(
                session, context=context, name=f"pilot-dev-{uuid4()}"
            )
            dev_base = await datasets.create_version(
                session,
                context=context,
                dataset_id=dev.id,
                items=[_item("dev-baseline", split="DEV", ordinal=0)],
            )
        imported = await client.post(
            f"{feedback_path}/import-dev",
            json={
                "dataset_id": str(dev.id),
                "base_version_id": str(dev_base.id),
                "expected_review_version": reviewed.json()["review_version"],
            },
        )
        assert imported.status_code == 200, imported.text
        async with db_factory() as session:
            item = await session.scalar(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.dataset_version_id == UUID(imported.json()["id"]),
                    EvaluationDatasetItem.case_key == f"feedback-{feedback_id}",
                )
            )
            assert item.split == "DEV"
            assert item.source_provenance["feedback_id"] == feedback_id
            assert item.source_provenance["source_id"] == run_id

        async def streamed_version(token: str) -> UUID:
            response = await client.post(f"{turns}/stream", json={**payload, "client_token": token})
            assert response.status_code == 200, response.text
            run_id = UUID(response.headers["X-AgentHub-Run-Id"])
            async with db_factory() as session:
                return await session.scalar(
                    select(AgentRun.agent_version_id).where(AgentRun.id == run_id)
                )

        assert await streamed_version("before-sse") == before.id
        # Simulate submission stopping after the Turn is durable and before the Run exists.
        await ThreadService(db_factory, thread_protection=ThreadProtection()).open_turn(
            context,
            thread_id,
            user_input=payload["input_text"],
            client_token="orphan-before-switch",
            agent_version_id=before.id,
        )

        await ExperimentRunner(
            db_factory,
            driver=_VerifiedCountingDriver(db_factory),
            build_identity_provider=StaticBuildIdentityProvider("e" * 40),
        ).execute(run_id=run.id, owner="pilot-deterministic-worker", settings=settings)
        async with db_factory() as session:
            metrics = EvaluationMetricsService()
            await metrics.materialize_metrics(session, context=context, run_id=run.id)
            comparison = await metrics.create_comparison(
                session,
                context=context,
                run_id=run.id,
                baseline_variant_id=baseline.id,
                candidate_variant_id=candidate.id,
            )
            other_policy = await gate.create_policy(
                session,
                context=context,
                name=f"other-policy-{uuid4()}",
                description=None,
                policy_json={"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]},
            )
            other_decision = await gate.create_decision(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=other_policy.id,
            )
            assert other_decision.status == "PASS"
        wrong_policy = await client.post(
            f"{release}/activate",
            json={
                "operation_id": str(uuid4()),
                "expected_active_version_id": str(before.id),
                "candidate_version_id": str(candidate.agent_version_id),
                "run_id": str(run.id),
                "comparison_id": str(comparison.id),
                "decision_id": str(other_decision.id),
                "reason": "Check separation from other policies.",
            },
        )
        assert wrong_policy.status_code == 404, wrong_policy.text
        async with db_factory() as session:
            decision = await gate.create_decision(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=policy.id,
            )
        assert decision.status == "PASS"
        manager = context.model_copy(
            update={"permissions": frozenset({"workspace_read", "evaluation_read", MANAGE_RELEASE})}
        )
        developer = context.model_copy(
            update={"permissions": context.permissions - {MANAGE_RELEASE}}
        )
        async with db_factory() as session:
            with pytest.raises(AgentHubError) as denied:
                await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                    session,
                    developer,
                    before.agent_id,
                    operation_id=uuid4(),
                    expected_active_version_id=before.id,
                    candidate_version_id=candidate.agent_version_id,
                    run_id=run.id,
                    comparison_id=comparison.id,
                    decision_id=decision.id,
                    reason="Unauthorized.",
                )
            assert denied.value.status_code == 403

        class CommitFailure(Exception):
            pass

        async with db_factory() as session:

            async def fail_commit() -> None:
                raise CommitFailure

            session.commit = fail_commit
            with pytest.raises(CommitFailure):
                await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                    session,
                    manager,
                    before.agent_id,
                    operation_id=uuid4(),
                    expected_active_version_id=before.id,
                    candidate_version_id=candidate.agent_version_id,
                    run_id=run.id,
                    comparison_id=comparison.id,
                    decision_id=decision.id,
                    reason="Failure injection.",
                )
        unchanged = await client.get(release)
        assert unchanged.json()["active_version_id"] == str(before.id)
        assert unchanged.json()["last_transition"] is None

        activation = {
            "expected_active_version_id": str(before.id),
            "candidate_version_id": str(candidate.agent_version_id),
            "run_id": str(run.id),
            "comparison_id": str(comparison.id),
            "decision_id": str(decision.id),
            "reason": "Verified synthetic pilot.",
        }
        changed_decision = await client.post(
            f"{release}/activate",
            json={
                **activation,
                "decision_id": str(other_decision.id),
                "operation_id": str(uuid4()),
            },
        )
        assert changed_decision.status_code == 409, changed_decision.text
        assert "AGENT_RELEASE_GATE_DECISION_CHANGED" in changed_decision.text
        wrong_candidate = await client.post(
            f"{release}/activate",
            json={**activation, "candidate_version_id": str(uuid4()), "operation_id": str(uuid4())},
        )
        assert wrong_candidate.status_code == 404
        publisher_id = outsider["user"].id
        membership = await client.post(
            f"/api/v1/organizations/{base['organization_id']}/members",
            json={"user_id": str(publisher_id), "role": "MEMBER"},
        )
        assert membership.status_code == 202, membership.text
        async with _client(app, publisher_id, settings) as publisher:
            inbox = "/api/v1/organization-invitations"
            (invite,) = (await publisher.get(inbox)).json()
            assert invite["organization_id"] == str(base["organization_id"])
            accepted = await publisher.post(f"{inbox}/{invite['id']}/accept")
            assert accepted.status_code == 201, accepted.text
        assignment = await client.post(
            f"{prefix}/members", json={"user_id": str(publisher_id), "role": "RELEASE_MANAGER"}
        )
        assert assignment.status_code == 201, assignment.text
        requests = [{**activation, "operation_id": str(uuid4())} for _ in range(2)]
        async with _client(app, publisher_id, settings) as publisher:
            can_publish = await publisher.get(release)
            assert can_publish.status_code == 200 and can_publish.json()["can_manage"] is True
            switch, rival = await asyncio.gather(
                *(publisher.post(f"{release}/activate", json=body) for body in requests)
            )
        assert sorted([switch.status_code, rival.status_code]) == [200, 409]
        winner, winner_input = (
            (switch, requests[0]) if switch.status_code == 200 else (rival, requests[1])
        )
        state = winner.json()
        assert state["active_version_id"] == str(candidate.agent_version_id)
        assert state["last_transition"]["gate_decision_id"] == str(decision.id)
        assert state["last_transition"]["actor_user_id"] == str(publisher_id)
        async with _client(app, publisher_id, settings) as publisher:
            replay = await publisher.post(f"{release}/activate", json=winner_input)
            assert replay.status_code == 200 and replay.json() == state, replay.text
            conflict = await publisher.post(
                f"{release}/activate", json={**winner_input, "reason": "Different intent"}
            )
            assert conflict.status_code == 409
            changed = await client.patch(
                f"{prefix}/members/{publisher_id}", json={"role": "DEVELOPER"}
            )
            assert changed.status_code == 200, changed.text
            denied = await publisher.post(f"{release}/activate", json=winner_input)
            assert denied.status_code == 403
            denied_policy = await publisher.post(
                f"{prefix}/evaluation/release-gate-policies",
                json={"name": "Denied policy", "policy_json": {"rules": []}},
            )
            assert denied_policy.status_code == 403

        assert await streamed_version("after-sse") == candidate.agent_version_id
        assert await streamed_version("orphan-before-switch") == before.id
        later = await client.post(turns, json={**payload, "client_token": "after"})
        assert later.status_code == 201, later.text
        assert later.json()["agent_version_id"] == str(candidate.agent_version_id)
        retry = await client.post(turns, json=payload)
        assert retry.status_code == 201, retry.text
        assert retry.json()["run_id"] == first.json()["run_id"]
        assert retry.json()["agent_version_id"] == str(before.id)

        rollback = await client.post(
            f"{release}/rollback",
            json={
                "operation_id": str(uuid4()),
                "expected_active_version_id": str(candidate.agent_version_id),
                "reason": "Exercise controlled rollback.",
            },
        )
        assert rollback.status_code == 200, rollback.text
        assert rollback.json()["active_version_id"] == str(before.id)
        assert await streamed_version("after-rollback") == before.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rules", "status", "error_code"),
    [
        (
            [{"metric": "task_success", "rule": "MAX_VALUE", "threshold": 0}],
            "FAIL",
            "AGENT_RELEASE_GATE_NOT_PASSED",
        ),
        (
            [{"metric": "success_rate_delta", "rule": "NON_INFERIORITY", "threshold": 0.05}],
            "INCONCLUSIVE",
            "AGENT_RELEASE_GATE_NOT_PASSED",
        ),
        (
            [{"metric": "task_success", "rule": "NO_REGRESSION"}],
            "PASS",
            "AGENT_RELEASE_EVIDENCE_INSUFFICIENT",
        ),
    ],
)
async def test_holdout_without_formal_pass_keeps_baseline(db_factory, rules, status, error_code):
    gate = EvaluationReleaseGateService()
    releases = AgentReleaseService(release_qualification=ReleaseQualification())
    async with db_factory() as session:
        base = await _seed(session, label=f"gate-{status}-{uuid4().hex}")
        before = base["version"]
        owner = base["context"].model_copy(
            update={
                "permissions": frozenset(
                    {
                        MANAGE_RELEASE,
                        "workspace_read",
                        "evaluation_run",
                    }
                )
            }
        )
        policy = await gate.create_policy(
            session,
            context=owner,
            name=f"gate-{uuid4()}",
            description=None,
            policy_json={"rules": rules},
        )
        await releases.enable(session, owner, before.agent_id, policy_id=policy.id)
        run, baseline, candidate, context = await _release_run(session, base)
    settings = Settings(testing=True)
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(
        run_id=run.id,
        owner="pilot-deterministic-worker",
        settings=settings,
    )
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await metrics.create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        decision = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert decision.status == status
        with pytest.raises(AgentHubError) as blocked:
            await releases.activate(
                session,
                owner,
                before.agent_id,
                operation_id=uuid4(),
                expected_active_version_id=before.id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=comparison.id,
                decision_id=decision.id,
                reason="Test non-passing evidence.",
            )
        assert blocked.value.code == error_code

    async with db_factory() as session:
        state = await releases.get_state(session, owner, before.agent_id)
        assert state.active_version_id == before.id and state.last_transition is None
