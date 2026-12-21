"""Online observation must not recover synthetic evaluation runs as production traffic."""

from functools import partialmethod
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from apps.worker.tasks.evaluation_online import TASK
from packages.agent_runtime.models import AgentRun, RunStep
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.models import InteractiveEpisode, InteractiveEpisodeTurn
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.service import OnlineEvaluationService
from packages.evaluation.online.terminal import ONLINE_TASK
from packages.evaluation.policy.binding import create_or_get_binding
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.runner import ExperimentRunner
from packages.threads.models import AgentThread, ThreadTurn
from tests.integration import test_eval_online_worker_rls as isolated
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7c_experiment_runner import _ready_run

pytestmark = isolated.pytestmark
private_network = isolated.private_network
isolated_pg = isolated.isolated_pg
db = isolated.db
cluster = isolated.cluster
rls_env = isolated.rls_env


async def _fixtures(db):
    async with db() as session:
        base = await _seed(session, label=f"source-{uuid4().hex}")
        ws, actor, version = base["workspace_id"], base["user"].id, base["version"]
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                ExperimentService,
                "create_experiment",
                partialmethod(ExperimentService.create_experiment, legacy_mode=True),
            )
            exp = await _ready_run(session, base, case_count=1)
        assert exp.execution_policy_version_id is None
        await ExperimentRunner(db).prepare_run(session, run_id=exp.id)
        case = await session.scalar(select(Case).where(Case.experiment_run_id == exp.id))
        thread = AgentThread(
            workspace_id=ws, agent_id=version.agent_id, title="synthetic", created_by=actor
        )
        session.add(thread)
        await session.flush()
        await OnlineEvaluationService(session).create_policy(
            workspace_id=ws,
            created_by=actor,
            name="full",
            status="PUBLISHED",
            sample_rate_bps=10000,
            salt="test",
        )
        ids = {name: uuid4() for name in ("case", "turn", "marker", "bound", "ordinary")}
        for key in ids.values():
            session.add(
                AgentRun(
                    id=key,
                    workspace_id=ws,
                    agent_version_id=version.id,
                    resolved_spec_hash=version.resolved_spec_hash,
                    created_by=actor,
                    thread_id=thread.id,
                    input_text="synthetic",
                    final_output="synthetic",
                    status="SUCCEEDED",
                    completed_at=func.clock_timestamp(),
                )
            )
        await session.flush()
        case.agent_run_id = ids["case"]
        turn = ThreadTurn(
            workspace_id=ws,
            thread_id=thread.id,
            sequence=1,
            user_input="synthetic",
            agent_run_id=ids["turn"],
            client_token=uuid4().hex,
            input_hash="1" * 64,
        )
        episode = InteractiveEpisode(
            case_id=case.id,
            workspace_id=ws,
            instance_id=case.id,
            reserved_thread_id=thread.id,
            thread_id=thread.id,
            seed=0,
            fixture_ref="support_customer",
            fixture_hash="2" * 64,
            env_kind="support_fixture",
            env_version="environment-v2",
            simulator_version="scripted-disclosure-v1",
            driver_version="interactive-driver-v2",
            input_hash="3" * 64,
            policy_hash="4" * 64,
            prepare_stage="PREPARED",
        )
        session.add_all([turn, episode])
        await session.flush()
        session.add(
            InteractiveEpisodeTurn(
                workspace_id=ws,
                case_id=case.id,
                turn_index=1,
                client_token=turn.client_token,
                input_hash=turn.input_hash,
                thread_turn_id=turn.id,
                agent_run_id=ids["turn"],
            )
        )
        for key in ("marker", "ordinary"):
            session.add(
                RunStep(
                    workspace_id=ws,
                    agent_run_id=ids[key],
                    sequence_number=1,
                    kind="PREPARE",
                    status="SUCCEEDED",
                    safe_metadata={"evaluation": key == "marker"},
                )
            )
        policies = EvaluationPolicyService(session)
        draft = await policies.create_draft(workspace_id=ws, created_by=actor, name="synthetic")
        await policies.publish(workspace_id=ws, version_id=draft.id)
        bindings = [
            await create_or_get_binding(
                session,
                workspace_id=ws,
                agent_run_id=ids[key],
                experiment_run_id=uuid4(),
                policy_version_id=draft.id,
                principal_id=actor,
            )
            for key in ("marker", "bound")
        ]
        await session.commit()
        await session.delete(bindings[0])
        await session.commit()
        return ws, ids


@pytest.mark.parametrize("path", ["delivery", "sweep"])
async def test_ignore_evaluation_sources_under_rls(db, cluster, rls_env, path):
    ws, ids = await _fixtures(db)
    async with db.begin() as session:
        await session.execute(
            text("GRANT SELECT (id,workspace_id) ON agent_runs TO agenthub_control")
        )
        await session.execute(
            text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agenthub_worker")
        )
        await session.execute(
            text(
                "GRANT SELECT (workspace_id,status,sample_rate_bps) "
                "ON evaluation_online_policies TO agenthub_worker"
            )
        )
    client, broker, launch = cluster
    launch(**rls_env)
    assert client.blpop("ready", timeout=60)

    def send(task, *args):
        job = broker.send_task(task, args=args, ignore_result=True)
        assert client.blpop(task, timeout=30) == (task, f"{job.id}:SUCCESS")

    if path == "delivery":
        for run_id in ids.values():
            send(ONLINE_TASK, str(ws), str(run_id))
    else:
        send(TASK)
    async with db() as session:
        samples = list(await session.scalars(select(Sample).where(Sample.workspace_id == ws)))
        assert [
            key for key, run in ids.items() if any(s.source_run_id == run for s in samples)
        ] == ["ordinary"]
        assert len(samples) == 1 and samples[0].state == "SCORED"
