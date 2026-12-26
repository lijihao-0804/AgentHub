"""Real PostgreSQL plan and HTTP report; only synthetic local receipt data."""

from uuid import uuid4

from apps.api.app import create_app
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from tests.integration import test_eval_v3_external as api
from tests.integration import test_m7b_experiments as fixture
from tests.integration.test_ae10_evidence_view import _client

db_factory = fixture.db_factory
migrated_database = fixture.migrated_database
pytestmark = api.pytestmark


async def test_external_reliability_keeps_frozen_slots_through_replay_and_finish(db_factory):
    async with db_factory() as session:
        base = await fixture._seed(session, label=f"coverage-{uuid4().hex}")
        ctx = fixture._manager_context(base)
        _, version = await fixture._published_version(
            session,
            base,
            items=[
                fixture._item(f"hidden-{i}", split="DEV", ordinal=i, category="KNOWLEDGE_QA")
                for i in range(2)
            ],
        )
        pricing = await fixture._pricing(session, base)
        service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
        exp = await service.create_experiment(
            session,
            context=ctx,
            name="coverage",
            description=None,
            dataset_version_id=version.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=2,
        )
        variants = []
        for i in range(2):
            variant = await service.add_variant(
                session,
                context=ctx,
                experiment_id=exp.id,
                label=f"hidden-variant-{i}",
                agent_version_id=base["version"].id,
                pricing_snapshot_id=pricing.id,
                ordinal=i,
            )
            variants.append(str(variant.id))
        await service.finalize_experiment(session, context=ctx, experiment_id=exp.id)
        settings = Settings(testing=True)
        app = create_app(settings)
        app.state.db_session_factory = db_factory
        root = f"/api/v1/workspaces/{base['workspace_id']}/evaluation"
        start = f"{root}/experiments/{exp.id}/external-runs"
        client = _client(app, base["user"].id, settings)

    async with client:
        opened = await client.post(start, json=api.plan())
        assert opened.status_code == 200, opened.text
        manifest = opened.json()
        path = f"{root}/experiment-runs/{manifest['run_id']}/external-results"
        initial = (await client.get(path)).json()["reliability"]["overall"]
        assert initial["planned_trials"] == initial["missing_trials"] == 8
        assert initial["pass_hat_k"] is None
        data = api.batch(manifest)
        receipts = []
        for trial, receipt in zip(manifest["trials"], data["receipts"], strict=True):
            if trial["variant_id"] == variants[1]:
                if trial["case_key"] == "hidden-1":
                    if trial["repetition_index"] == 1:
                        continue
                    del receipt["checks"]["safety"]
                    receipt["checks"]["correctness"] = "FAIL"
                elif trial["repetition_index"] == 1:
                    receipt["checks"]["correctness"] = "FAIL"
            receipts.append(receipt)
        data["receipts"] = receipts[::-1]
        assert (await client.post(path, json=data)).json()["accepted"] == 7
        partial = (await client.get(path)).json()
        assert (await client.post(path, json=data)).json()["duplicates"] == 7
        finished = await client.post(path + "/finish", json={"plan_hash": manifest["plan_hash"]})
        assert finished.status_code == 200
        final = (await client.get(path)).json()
        assert final["status"] == "FAILED"
        assert final["summary"] == partial["summary"]
        assert final["summary"]["strict_rate"] == 5 / 8
        assert final["summary"]["failed"] == 2
        report = final["reliability"]
        assert report == partial["reliability"]
        assert "hidden-" not in str(report)
        groups = {v["variant_id"]: v for v in report["variants"]}
        assert groups[variants[0]]["all_passed_cases"] == 2
        assert groups[variants[1]]["unstable_cases"] == 1
        assert groups[variants[1]]["incomplete_cases"] == 1
        overall = report["overall"]
        assert overall["missing_trials"] == overall["checks"]["safety"]["missing"] == 1
        assert overall["checks"]["safety"]["coverage_rate"] == 6 / 8
        assert overall["pass_hat_k"] == 2 / 3
        assert overall["pass_hat_k_all_cases"] == 2 / 4
