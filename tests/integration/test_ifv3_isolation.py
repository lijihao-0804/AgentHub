"""Synthetic IF V3 boundary checks through ASGI and the migrated PostgreSQL schema."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.control_plane.models import WorkspaceMembership
from packages.evaluation import external
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.models import EvaluationExperimentRun as Run
from tests.integration import test_eval_v3_external as fx

db_factory = fx.db_factory
migrated_database = fx.migrated_database
pytestmark = fx.pytestmark


async def _open(client, root, start, request):
    response = await client.post(start, json=request)
    assert response.status_code == 200
    manifest = response.json()
    run = f"{root}/experiment-runs/{manifest['run_id']}"
    return manifest, run, run + "/external-results"


def _review(batch):
    return {
        "plan_hash": batch["plan_hash"],
        "reviews": [
            {
                "case_execution_key": row["case_execution_key"],
                "evidence_hash": row["evidence_hash"],
                "review_hash": f"{i + 100:064x}",
                "verdict": "PASS",
            }
            for i, row in enumerate(batch["receipts"])
        ],
    }


async def test_request_namespace_and_receipts_cannot_cross_workspaces(db_factory):
    first, root, start = await fx.setup(db_factory, 1)
    second, other_root, other_start = await fx.setup(db_factory, 1)
    async with first, second:
        request = fx.plan()
        a, run, path = await _open(first, root, start, request)
        b, _, other_path = await _open(second, other_root, other_start, request)
        assert a["run_id"] != b["run_id"] and a["plan_hash"] != b["plan_hash"]
        assert a["exposure_index"] == b["exposure_index"] == 1
        batch = fx.batch(a)
        assert (await first.post(path, json=batch)).json()["accepted"] == 1
        for prefix in (run, run.replace(root, other_root)):
            for suffix in ("", "/external-results", "/case-results", "/progress", "/metrics"):
                response = await second.get(prefix + suffix)
                assert response.status_code == 404
                assert a["plan_hash"] not in response.text
            response = await second.post(prefix + "/external-results/reviews", json=_review(batch))
            assert response.status_code == 404
        for payload in (batch, {**fx.batch(b), "receipts": batch["receipts"]}):
            assert (await second.post(other_path, json=payload)).status_code == 409
        assert (await second.get(other_path)).json()["summary"]["reported"] == 0
        assert (await first.get(path)).json()["summary"]["reviewed"] == 0


async def test_release_gate_rejected_without_exposure_and_native_run_cannot_be_adopted(db_factory):
    actors = []
    client, root, start = await fx.setup(db_factory, 1, purpose="RELEASE_GATE", actors=actors)
    async with client:
        request = fx.plan()
        rejected = await client.post(start, json=request)
        assert rejected.status_code == 409 and "cannot qualify" in rejected.text
        experiment = start.removesuffix("/external-runs")
        assert (await client.get(experiment + "/runs")).json() == []
        # Allocate a native run via the service without ever submitting it to a queue.
        async with db_factory() as session:
            native, index = await ExperimentService().create_run(
                session, context=actors[0], experiment_id=UUID(experiment.rsplit("/", 1)[1])
            )
            assert index == 1
            run = f"{root}/experiment-runs/{native.id}"
        path = run + "/external-results"
        assert (await client.get(path)).status_code == 404
        assert (
            await client.post(path + "/finish", json={"plan_hash": "0" * 64})
        ).status_code == 404
        assert (await client.get(run)).json()["status"] == "QUEUED"


async def test_confirmed_external_pass_never_becomes_native_success(db_factory):
    peers = []
    client, root, start = await fx.setup(db_factory, 1, peers=peers)
    async with client, peers[0] as peer, peers[1] as viewer:
        manifest, run, path = await _open(client, root, start, fx.plan())
        data = fx.batch(manifest)
        assert (await client.post(path, json=data)).json()["status"] == "SUCCEEDED"
        assert (await peer.post(path + "/reviews", json=_review(data))).json()["accepted"] == 1
        assert (await viewer.get(path)).json()["summary"]["confirmed_passed"] == 1
        (case,) = (await viewer.get(run + "/case-results")).json()["items"]
        assert case["observation"] == {} and case["agent_run_id"] is None
        assert case["task_success"]["status"] == "NOT_AVAILABLE"
        assert case["task_success"]["value"] is None
        gate = f"/comparisons/{uuid4()}/release-gates"
        for suffix in (
            "/metrics",
            "/statistics",
            "/failure-taxonomy",
            "/evolution-proposals",
            "/comparisons",
            gate,
            f"/case-results/{case['id']}/evidence",
        ):
            response = await viewer.get(run + suffix)
            assert response.status_code == 409, suffix
            assert response.json()["error"]["code"] == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
        for suffix, body in (
            ("/metrics", {}),
            (gate, {"policy_id": str(uuid4())}),
        ):
            response = await client.post(run + suffix, json=body)
            assert response.status_code == 409, suffix
            assert response.json()["error"]["code"] == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
        assert (await viewer.post(run + "/metrics")).status_code == 403


async def test_result_read_rechecks_membership_after_role_change(db_factory):
    peers, actors = [], []
    client, root, start = await fx.setup(db_factory, 1, actors=actors, peers=peers)
    async with client, peers[0] as peer, peers[1] as viewer:
        manifest, _, path = await _open(client, root, start, fx.plan())
        data = fx.batch(manifest)
        assert (await client.post(path, json=data)).status_code == 200
        assert (await peer.get(path)).status_code == (await viewer.get(path)).status_code == 200
        async with db_factory() as session:
            member = await session.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == UUID(actors[0].workspace_id),
                    WorkspaceMembership.role == "DEVELOPER",
                )
            )
            member.role = "APPROVER"
            await session.commit()
        # Same bearer, same workspace, still a member but lacking evaluation_read.
        denied = await peer.get(path)
        assert denied.status_code == 403 and manifest["plan_hash"] not in denied.text
        assert (await peer.post(path + "/reviews", json=_review(data))).status_code == 403
        assert (await viewer.get(path)).json()["summary"]["reviewed"] == 0


@pytest.mark.parametrize(
    ("channel", "required", "other"),
    [("VOICE", "fidelity", "rendered"), ("INTERACTIVE_UI", "rendered", "fidelity")],
)
async def test_no_substitute_for_channel_evidence_or_retroactive_pass(
    db_factory, channel, required, other
):
    peers = []
    client, root, start = await fx.setup(db_factory, 5, peers=peers)
    async with client, peers[0] as peer, peers[1] as viewer:
        manifest, _, path = await _open(client, root, start, {**fx.plan(), "channel": channel})
        assert required in manifest["required_checks"] and other not in manifest["required_checks"]
        data = fx.batch(manifest)
        rows = data["receipts"]
        rows[0]["checks"][other] = "PASS"
        rows[1]["checks"][required] = "INCONCLUSIVE"
        rows[2]["checks"].update({required: "PASS", "isolation": "FAIL"})
        rows[3]["checks"][required] = "PASS"
        rows[4]["status"] = "NO_ANSWER"
        assert (await client.post(path, json=data)).status_code == 422
        rows[4]["checks"] = {}
        for spoof in ({"verdict": "PASS"}, {"source": "native"}, {"review_verdict": "PASS"}):
            forged = {**data, "receipts": [*rows[1:], {**rows[0], **spoof}]}
            assert (await client.post(path, json=forged)).status_code == 422
        assert (await viewer.get(path)).json()["summary"]["reported"] == 0
        assert (await client.post(path, json=data)).json()["accepted"] == 5
        review = _review(data)
        assert (await peer.post(path + "/reviews", json=review)).status_code == 409
        assert (await viewer.get(path)).json()["summary"]["reviewed"] == 0
        review["reviews"].pop()
        assert (await peer.post(path + "/reviews", json=review)).json()["accepted"] == 4
        report = (await viewer.get(path)).json()
        assert [r["verdict"] for r in report["rows"]] == [
            "INCONCLUSIVE",
            "INCONCLUSIVE",
            "FAIL",
            "PASS",
            "FAIL",
        ]
        summary = report["summary"]
        assert summary["passed"] == summary["confirmed_passed"] == 1
        assert summary["strict_rate"] == summary["confirmed_strict_rate"] == 1 / 5
        assert summary["conditional_rate"] == 1 / 4
        assert (await client.post(path, json=data)).json()["duplicates"] == 5
        rows[0]["checks"][required] = "PASS"
        assert (await client.post(path, json=data)).status_code == 409
        assert (await viewer.get(path)).json() == report


async def test_expiry_at_exact_deadline_allows_readback_but_no_new_receipts(
    db_factory, monkeypatch
):
    client, root, start = await fx.setup(db_factory)
    async with client:
        request = {**fx.plan(), "ttl_seconds": 60}
        manifest, run, path = await _open(client, root, start, request)
        data = fx.batch(manifest)
        first = {**data, "receipts": data["receipts"][:1]}
        assert (await client.post(path, json=first)).json()["accepted"] == 1
        deadline = datetime.fromisoformat(manifest["expires_at"])

        class AtDeadline(datetime):
            @classmethod
            def now(cls, tz=None):
                assert tz == UTC
                return deadline

        monkeypatch.setattr(external, "datetime", AtDeadline)
        replay = (await client.post(start, json=request)).json()
        for key in ("run_id", "plan_hash", "expires_at", "exposure_index"):
            assert replay[key] == manifest[key]
        assert (await client.post(path, json=data)).status_code == 409
        assert (await client.post(path, json=first)).json()["duplicates"] == 1
        assert (await client.post(start, json={**request, "ttl_seconds": 61})).status_code == 409
        for _ in range(2):
            closed = await client.post(path + "/finish", json={"plan_hash": manifest["plan_hash"]})
            assert closed.json()["status"] == "FAILED"
        assert (await client.get(run)).json()["failure_code"] == "EXTERNAL_EXPIRED"
        summary = (await client.get(path)).json()["summary"]
        assert summary["reported"] == summary["missing"] == 1
        assert summary["strict_rate"] == 0.5 and summary["cost_cny"] is None


async def test_only_creator_can_close_even_on_terminal_replay(db_factory):
    peers = []
    client, root, start = await fx.setup(db_factory, 1, peers=peers)
    async with client, peers[0] as peer, peers[1] as viewer:
        request = fx.plan()
        manifest, run, path = await _open(client, root, start, request)
        finish = {"plan_hash": manifest["plan_hash"]}
        assert (await peer.post(start, json=request)).status_code == 409
        assert (await viewer.post(start, json=request)).status_code == 403
        for phase in ("RUNNING", "SUCCEEDED"):
            assert (await viewer.get(path)).json()["status"] == phase
            assert (await peer.post(path + "/finish", json=finish)).status_code == 404
            assert (await peer.post(path, json=fx.batch(manifest))).status_code == 404
            assert (await peer.post(run + "/cancel")).status_code == 404, phase
            if phase == "RUNNING":
                assert (await client.post(path, json=fx.batch(manifest))).status_code == 200
        assert (await client.post(run + "/cancel")).json()["status"] == "SUCCEEDED"


async def test_cached_native_artifacts_do_not_qualify_external_source(db_factory):
    """Simulate stale pre-fence artifacts. List and detail must agree on source eligibility."""
    client, root, start = await fx.setup(db_factory, 1)
    async with client:
        manifest, run, path = await _open(client, root, start, fx.plan())
        assert (await client.post(path, json=fx.batch(manifest))).json()["status"] == "SUCCEEDED"
        rid = UUID(manifest["run_id"])
        scoring_id = uuid4()
        async with db_factory() as session:
            source = await session.get(Run, rid)
            common = dict(workspace_id=source.workspace_id, experiment_run_id=rid)
            session.add_all(
                [
                    EvaluationScoringRun(
                        id=scoring_id,
                        workspace_id=source.workspace_id,
                        source_experiment_run_id=rid,
                        revision=1,
                        state="COMPLETED",
                        method_version="synthetic",
                        evidence_snapshot_hash="a" * 64,
                        metrics_snapshot={"passed": True},
                        created_by=source.created_by,
                    ),
                    EvaluationEvidenceRecord(
                        **common,
                        kind="SYNTHETIC",
                        source_service="synthetic",
                        payload_hash="b" * 64,
                        dedup_key=uuid4().hex,
                    ),
                    EvaluationEvidenceAssessment(
                        **common,
                        revision=1,
                        verifier_version="synthetic",
                        verified_level="FULL",
                        facts_hash="c" * 64,
                        assessment_hash="d" * 64,
                    ),
                ]
            )
            await session.commit()
        assert (await client.get(f"{root}/scoring-runs/{scoring_id}/status")).status_code == 404
        rescore = await client.post(run + "/scoring-runs", json={"execute": False})
        assert rescore.status_code == 409
        assert rescore.json()["error"]["code"] == "EVALUATION_EXTERNAL_RUN_UNSUPPORTED"
        leaked = []
        for name, url in (
            ("scoring-runs", f"{root}/scoring-runs/{rid}"),
            ("evidence", run + "/evidence"),
            ("evidence-assessments", run + "/evidence-assessments"),
        ):
            response = await client.get(url)
            if response.status_code == 200:
                if response.json() != []:
                    leaked.append(name)
            else:
                assert response.status_code in (404, 409)
        assert not leaked


async def test_result_cannot_upgrade_missing_voice_evidence_by_cached_verdict(db_factory):
    """Inject a stale projection without changing the receipt or its original checks."""
    peers = []
    client, root, start = await fx.setup(db_factory, 1, peers=peers)
    async with client, peers[0] as peer, peers[1] as viewer:
        manifest, _, path = await _open(client, root, start, {**fx.plan(), "channel": "VOICE"})
        batch = fx.batch(manifest)
        assert (await client.post(path, json=batch)).status_code == 200
        assert (await peer.post(path + "/reviews", json=_review(batch))).status_code == 200
        before = (await viewer.get(path)).json()
        assert before["summary"]["unknown"] == 1
        assert before["summary"]["confirmed_passed"] == 0
        async with db_factory() as session:
            case = await session.scalar(
                select(Case).where(Case.experiment_run_id == UUID(manifest["run_id"]))
            )
            proof = {**case.observation["external"], "verdict": "PASS", "reason": None}
            case.observation = {**case.observation, "external": proof}
            await session.commit()
        result = await viewer.get(path)
        if result.status_code == 200:
            assert result.json() == before
        else:
            assert result.status_code == 409


async def test_missing_trial_cannot_inherit_another_trials_final(db_factory):
    """A partial restore must not turn a closed, unreported trial into a second pass."""
    client, root, start = await fx.setup(db_factory)
    async with client:
        manifest, _, path = await _open(client, root, start, fx.plan())
        data = fx.batch(manifest)
        absent = data["receipts"].pop()
        assert (await client.post(path, json=data)).json()["accepted"] == 1
        finish = await client.post(path + "/finish", json={"plan_hash": manifest["plan_hash"]})
        assert finish.json()["status"] == "FAILED"
        before = (await client.get(path)).json()
        assert before["summary"]["missing"] == 1
        async with db_factory() as session:
            rows = await session.scalars(
                select(Case).where(Case.experiment_run_id == UUID(manifest["run_id"]))
            )
            cases = {case.case_execution_key: case for case in rows}
            target = cases[absent["case_execution_key"]]
            assert target.failure_code == "EXTERNAL_MISSING"
            target.observation = cases[data["receipts"][0]["case_execution_key"]].observation
            await session.commit()
        result = await client.get(path)
        if result.status_code == 200:
            assert result.json()["summary"] == before["summary"]
            assert result.json()["rows"] == before["rows"]
        else:
            assert result.status_code == 409
