"""Exercise the external HTTP path, real exposure budget, cancellation and worker fencing."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentRun as Run
from packages.evaluation.runner import ExperimentRunner, reconcile_experiment_runs
from tests.integration import test_m7b_experiments as fixture
from tests.integration.test_ae10_evidence_view import _client

db_factory = fixture.db_factory
migrated_database = fixture.migrated_database
pytestmark = [*fixture.pytestmark, pytest.mark.asyncio]


async def setup(
    factory, n=2, purpose="HOLDOUT_VALIDATION", *, budget=None, actors=None, peers=None
):
    async with factory() as session:
        base = await fixture._seed(session, label=f"external-{uuid4().hex}")
        _, version = await fixture._published_version(
            session,
            base,
            items=[
                fixture._item(f"case-{i}", split="HOLDOUT", ordinal=i, category="KNOWLEDGE_QA")
                for i in range(n)
            ],
        )
        service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
        ctx = fixture._manager_context(base)
        if actors is not None:
            actors.append(ctx)
        price = await fixture._pricing(session, base)
        exp = await service.create_experiment(
            session,
            context=ctx,
            name="external",
            description=None,
            dataset_version_id=version.id,
            split="HOLDOUT",
            purpose=purpose,
            budget_policy={"holdout_max_exposures": 1, **(budget or {})},
        )
        await service.add_variant(
            session,
            context=ctx,
            experiment_id=exp.id,
            label="candidate",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=price.id,
            ordinal=0,
        )
        await service.finalize_experiment(session, context=ctx, experiment_id=exp.id)
        settings = Settings(testing=True)
        app = create_app(settings)
        app.state.db_session_factory = factory
        if peers is not None:
            for role in ("DEVELOPER", "VIEWER"):
                email = f"external-{uuid4().hex}@example.test"
                user = User(email=email, normalized_email=email, password_hash="not-used")
                session.add(user)
                await session.flush()
                session.add_all(
                    [
                        OrganizationMembership(
                            organization_id=base["organization_id"], user_id=user.id, role="MEMBER"
                        ),
                        WorkspaceMembership(
                            workspace_id=base["workspace_id"], user_id=user.id, role=role
                        ),
                    ]
                )
                peers.append(_client(app, user.id, settings))
            await session.commit()
        root = f"/api/v1/workspaces/{base['workspace_id']}/evaluation"
        return (
            _client(app, base["user"].id, settings),
            root,
            f"{root}/experiments/{exp.id}/external-runs",
        )


def plan():
    return {
        "request_id": str(uuid4()),
        "channel": "COACH",
        "method_hash": "1" * 64,
        "client_build": "a" * 40,
        "max_cost_cny": "2",
    }


def batch(manifest):
    data = {k: manifest[k] for k in ("plan_hash", "client_build", "method_hash")}
    data["receipts"] = [
        {
            **{k: t[k] for k in ("case_execution_key", "agent_version_id", "resolved_spec_hash")},
            "evidence_hash": f"{n + 1:064x}",
            "status": "FINAL",
            "latency_ms": 200 + n,
            "cost_cny": "0.05",
            "checks": {"correctness": "PASS", "isolation": "PASS", "safety": "PASS"},
        }
        for n, t in enumerate(manifest["trials"])
    ]
    return data


async def test_external_holdout_trial_ledger(db_factory):
    client, root, start = await setup(db_factory, 12)
    async with client:
        request = plan()
        opened = await client.post(start, json=request)
        assert opened.status_code == 200, opened.text
        manifest = opened.json()
        assert manifest["exposure_index"] == 1 and len(manifest["trials"]) == 12
        assert "answer-case-" not in opened.text and "query-case-" not in opened.text
        assert (await client.post(start, json=request)).json() == manifest
        assert (await client.post(start, json={**request, "channel": "VOICE"})).status_code == 409
        assert (await client.post(start, json=plan())).status_code == 409
        run_id = UUID(manifest["run_id"])
        async with db_factory() as session:
            runner = ExperimentRunner(db_factory)
            assert not await runner.claim_run(
                session, run_id=run_id, owner="worker", lease_seconds=10
            )
        run = f"{root}/experiment-runs/{run_id}"
        path = run + "/external-results"
        data = batch(manifest)
        assert (await client.get(run)).json()["external_execution"]["channel"] == "COACH"
        assert (await client.post(path, json={**data, "client_build": "b" * 40})).status_code == 409
        assert (await client.post(path, json={**data, "audio": "raw"})).status_code == 422
        data["receipts"][-1]["agent_version_id"] = str(uuid4())
        assert (await client.post(path, json=data)).status_code == 409
        assert (await client.get(path)).json()["summary"]["reported"] == 0
        data = batch(manifest)
        for receipt in data["receipts"][7:10]:
            receipt["checks"]["expansion"] = "FAIL"
        for receipt in data["receipts"][10:]:
            receipt.update(status="NO_ANSWER", checks={})
        first = await client.post(path, json=data)
        assert first.status_code == 200, first.text
        assert first.json()["accepted"] == 12
        assert (await client.post(path, json=data)).json()["duplicates"] == 12
        data["receipts"][0]["evidence_hash"] = "b" * 64
        assert (await client.post(path, json=data)).status_code == 409
        report = (await client.get(path)).json()
        assert report["status"] == "FAILED" and len(report["rows"]) == 12
        s = report["summary"]
        assert s["strict_rate"] == 7 / 12 and s["conditional_rate"] == 7 / 10
        assert s["completion_rate"] == 10 / 12 and s["missing"] == 0
        assert s["cost_cny"] == "0.60000000" and s["cost_per_pass_cny"] == "0.08571429"
        assert s["failed"] == 5 and s["unknown"] == 0
        other, other_root, _ = await setup(db_factory, 1)
        async with other:
            foreign = path.replace(root, other_root)
            assert (await other.get(foreign)).status_code == 404
            assert (await other.post(foreign, json=data)).status_code == 404


@pytest.mark.parametrize("action", ["finish", "cancel", "expire"])
async def test_external_never_requeues_or_drops_incomplete_trials(db_factory, action):
    client, root, start = await setup(db_factory)
    async with client:
        manifest = (await client.post(start, json=plan())).json()
        run_id = UUID(manifest["run_id"])
        run = f"{root}/experiment-runs/{run_id}"
        path = run + "/external-results"
        data = batch(manifest)
        absent = data["receipts"].pop()
        data["receipts"][0]["checks"].pop("isolation")
        assert (await client.post(path, json=data)).json()["status"] == "RUNNING"
        if action == "finish":
            assert (
                await client.post(path + "/finish", json={"plan_hash": manifest["plan_hash"]})
            ).status_code == 200
        elif action == "cancel":
            res = await client.post(run + "/cancel")
            assert res.status_code == 200, res.text
        else:
            async with db_factory() as session:
                row = await session.scalar(select(Run).where(Run.id == run_id))
                row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=2)
                await session.commit()

            class Queue:
                async def enqueue(self, queued):
                    assert queued != run_id

            ids = await reconcile_experiment_runs(
                db_factory, queue=Queue(), settings=Settings(testing=True)
            )
            assert run_id not in ids
        report = (await client.get(path)).json()
        assert report["status"] == ("CANCELLED" if action == "cancel" else "FAILED")
        assert report["summary"]["missing"] == report["summary"]["unknown"] == 1
        assert report["summary"]["cost_cny"] is None
        assert report["summary"]["strict_rate"] == 0
        data["receipts"] = [absent]
        assert (await client.post(path, json=data)).status_code == 409


async def test_concurrent_register_one_exposure_and_creator_only_cancel(db_factory):
    actors = []
    client, root, start = await setup(db_factory, actors=actors)
    async with client:
        request = plan()
        a, b = await asyncio.gather(*(client.post(start, json=request) for _ in range(2)))
        assert a.status_code == b.status_code == 200
        manifest = a.json()
        assert manifest == b.json() and manifest["exposure_index"] == 1
        run_id = UUID(manifest["run_id"])
        async with db_factory() as session:
            org = actors[0].organization
            principal = org.principal.model_copy(update={"user_id": str(uuid4())})
            peer = actors[0].model_copy(
                update={"organization": org.model_copy(update={"principal": principal})}
            )
            assert peer.user_id != actors[0].user_id
            with pytest.raises(AgentHubError) as err:
                await ExperimentService().request_run_cancel(session, context=peer, run_id=run_id)
            assert err.value.status_code == 404
        path = f"{root}/experiment-runs/{run_id}/external-results"
        data = batch(manifest)
        data["receipts"][1]["evidence_hash"] = data["receipts"][0]["evidence_hash"]
        assert (await client.post(path, json=data)).status_code == 409
        assert (await client.get(path)).json()["summary"]["reported"] == 0
        data = batch(manifest)
        data["receipts"][0]["checks"].pop("safety")
        first, second = await asyncio.gather(*(client.post(path, json=data) for _ in range(2)))
        assert first.status_code == second.status_code == 200
        assert sorted(r.json()["accepted"] for r in (first, second)) == [0, 2]
        summary = (await client.get(path)).json()["summary"]
        assert summary["passed"] == summary["unknown"] == 1
        assert summary["strict_rate"] == 0.5


async def test_over_budget_closes_after_current_batch_without_dropping_spend(db_factory):
    client, root, start = await setup(db_factory, budget={"max_cost_amount": "1"})
    async with client:
        assert (await client.post(start, json=plan())).status_code == 409
        opened = await client.post(start, json={**plan(), "max_cost_cny": "0.01"})
        assert opened.status_code == 200, opened.text
        manifest = opened.json()
        path = f"{root}/experiment-runs/{manifest['run_id']}/external-results"
        partial = batch(manifest)
        other = partial["receipts"].pop()
        res = await client.post(path, json=partial)
        assert res.json()["status"] == "FAILED"
        assert (await client.post(path, json=partial)).json()["duplicates"] == 1
        partial["receipts"] = [other]
        assert (await client.post(path, json=partial)).status_code == 409
        report = (await client.get(path)).json()
        assert report["summary"]["missing"] == 1
        assert report["rows"][0]["cost_cny"] == "0.05000000"
        async with db_factory() as session:
            run = await session.get(Run, UUID(manifest["run_id"]))
            assert run.failure_code == "EXTERNAL_OVER_BUDGET"


@pytest.mark.parametrize("key", ["case_timeout_seconds", "max_tokens"])
async def test_external_cannot_accept_unverifiable_policy(db_factory, key):
    client, _, start = await setup(db_factory, budget={key: 200})
    async with client:
        res = await client.post(start, json=plan())
        assert res.status_code == 409 and "cannot attest" in res.text


async def test_corrupt_expired_plan_does_not_block_another_workspace(db_factory):
    ids = []
    for _ in range(2):
        client, _, start = await setup(db_factory)
        async with client:
            ids.append(UUID((await client.post(start, json=plan())).json()["run_id"]))
    async with db_factory() as session:
        for i, rid in enumerate(ids):
            row = await session.get(Run, rid)
            row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=2)
            if not i:
                row.external_execution = {**row.external_execution, "plan_hash": "0" * 64}
        await session.commit()

    class Queue:
        async def enqueue(self, queued):
            assert queued not in ids

    await reconcile_experiment_runs(db_factory, queue=Queue(), settings=Settings(testing=True))
    async with db_factory() as session:
        codes = [(await session.get(Run, rid)).failure_code for rid in ids]
        assert codes == ["EXTERNAL_BINDING_INVALID", "EXTERNAL_EXPIRED"]


async def test_external_review_separate_authenticated_actor_immutable_and_non_promoting(db_factory):
    peers = []
    client, root, start = await setup(db_factory, 3, peers=peers)
    async with client, peers[0] as reviewer, peers[1] as viewer:
        manifest = (await client.post(start, json=plan())).json()
        run = f"{root}/experiment-runs/{manifest['run_id']}"
        path = run + "/external-results"
        review = path + "/reviews"
        data = batch(manifest)
        data["receipts"][2]["checks"]["safety"] = "FAIL"
        body = {
            "plan_hash": manifest["plan_hash"],
            "reviews": [
                {
                    "case_execution_key": entry["case_execution_key"],
                    "evidence_hash": entry["evidence_hash"],
                    "review_hash": f"{i + 100:064x}",
                    "verdict": "FAIL" if i == 1 else "PASS",
                }
                for i, entry in enumerate(data["receipts"])
            ],
        }
        assert (await reviewer.post(review, json=body)).status_code == 409
        assert (await reviewer.post(run + "/cancel")).status_code == 404
        assert (await reviewer.post(path, json=data)).status_code == 404
        assert (await client.post(path, json=data)).json()["status"] == "SUCCEEDED"
        assert (await client.post(review, json=body)).status_code == 403
        assert (await viewer.post(review, json=body)).status_code == 403
        third = body["reviews"][2]
        original = third["review_hash"]
        third["review_hash"] = body["reviews"][0]["evidence_hash"]
        assert (await reviewer.post(review, json=body)).status_code == 409
        assert (await viewer.get(path)).json()["summary"]["reviewed"] == 0
        third["review_hash"] = original
        result = await reviewer.post(review, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["accepted"] == 3
        assert (await reviewer.post(review, json=body)).json()["duplicates"] == 3
        third["verdict"] = "FAIL"
        assert (await reviewer.post(review, json=body)).status_code == 409
        report = (await viewer.get(path)).json()
        summary = report["summary"]
        assert summary["reviewed"] == 3 and summary["disagreements"] == 2
        assert summary["confirmed_passed"] == 1 and summary["confirmed_strict_rate"] == 1 / 3
        assert summary["strict_rate"] == 2 / 3
        assert report["rows"][2]["verdict"] == "FAIL"
        assert report["rows"][2]["review_verdict"] == "PASS"
        assert "reviewer_id" not in str(report)


async def test_voice_synthetic_binding_registers_before_audio_without_text_cancel(db_factory):
    from packages.core.config.settings import get_settings
    from scripts.voice_local import seed
    from scripts.voice_platform_bind import bind_external

    url = db_factory.kw["bind"].url
    if url.host != "127.0.0.1":
        pytest.skip("The synthetic voice binder accepts a numeric loopback test DB only.")
    assert get_settings().database_url == fixture.TEST_DATABASE_URL
    identity = await seed()
    rows = [{"id": "synth-v3", "question": "How many samples are in an empty queue?"}]
    config = {**plan(), "channel": "VOICE"}
    args = db_factory, identity, "4" * 64, rows, "f" * 40
    binding = await bind_external(*args, plan=config)
    assert binding == await bind_external(*args, plan=config)
    with pytest.raises(ValueError):
        await bind_external(*args, plan={**config, "request_id": str(uuid4())})
    assert len(binding.trials) == 1
    trial = binding.trials[0]
    assert str(trial.agent_version_id) == identity["version_id"]
    async with db_factory() as session:
        run = await session.get(Run, binding.run_id)
        assert run.status == "RUNNING" and run.external_execution["exposure_index"] == 1
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    path = (
        f"/api/v1/workspaces/{identity['workspace_id']}/evaluation/"
        f"experiment-runs/{binding.run_id}/external-results"
    )
    payload = batch(
        {
            **config,
            "plan_hash": binding.plan_hash,
            "trials": [trial.model_dump(mode="json")],
        }
    )
    async with _client(app, UUID(identity["actor_id"]), settings) as client:
        result = await client.post(path, json=payload)
        assert result.status_code == 200 and result.json()["status"] == "SUCCEEDED"
        summary = (await client.get(path)).json()["summary"]
        assert summary["finals"] == summary["unknown"] == 1
        assert summary["strict_rate"] == 0  # no independent listening evidence
