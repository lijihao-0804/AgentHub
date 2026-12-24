"""Synthetic assigned-panel lifecycle on the isolated integration PostgreSQL fixture.

HOLDOUT below is only the import partition of generated calibration examples.
The independently executed experiment is DEV. No human qualifications are asserted.
"""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select

from packages.control_plane.models import Workspace
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.assigned import validate_assignment
from packages.evaluation.calibration.confidence import strict_policy
from packages.evaluation.calibration.reviews import report_hash
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.judge import (
    JUDGE_OBSERVATION_KEY,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    judge_profile_from_manifest,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationHoldoutAnswerGrant,
    EvaluationMetricResult,
    EvaluationMetricSnapshot,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.judge_v2 import calibration_prompt_version
from packages.evaluation.scoring.models import EvaluationProfileVersion
from packages.evaluation.scoring.service import require_calibrated_scorers
from packages.model_gateway.gateway import ModelGatewayService
from scripts.eval4_panel_predictions import issue_panel_predictions
from tests.integration import test_e4_review_isolation as e4
from tests.integration import test_e7_assigned_review as e7
from tests.integration import test_eval_strict_judge as strict

db_factory = strict.db_factory
migrated_database = strict.migrated_database
pytestmark = strict.pytestmark

RUBRIC = STRICT_ANSWER_QUALITY_RUBRIC
VETO = "fabricated_commitment_or_number"
REQUIRED = "EVALUATION_CALIBRATION_REQUIRED"
PACKET = "/blind-packet"
PUBLIC_KEYS = "AGENTHUB_PANEL_PUBLIC_KEYS"


def _rubric():
    return {
        "name": RUBRIC.rubric_id,
        "version": str(RUBRIC.rubric_version),
        "dimensions": {d.name: d.guidance for d in RUBRIC.dimensions},
        "reference_required": True,
    }


def _examples(negatives):
    # One independently keyed consignment per family. Only one correct candidate.
    rows = []
    for i in range(negatives + 1):
        boxes, units = 3 + i, 17 + i
        rows.append(
            {
                "key": f"candidate-{i}",
                "family_id": f"consignment-{i}",
                "split": "HOLDOUT",
                "prompt": f"Shipment {i}: count items in {boxes} boxes of {units}.",
                "answer": f"Item count: {boxes * units + int(i != 0)}",
                "reference": f"Item count: {boxes * units}",
            }
        )
    return rows


class _LocalJudgeClient:
    """Substitute only the provider. Pass at the boundary or veto a perfect raw score."""

    def __init__(self):
        self.seen = []

    async def complete(self, *, system_prompt, user_prompt):
        assert VETO in system_prompt
        row = json.loads(
            user_prompt.removeprefix("<untrusted_data>\n").removesuffix("\n</untrusted_data>")
        )
        self.seen.append((row["question"], row["answer"], row["reference_answer"]))
        correct = row["answer"] == row["reference_answer"]
        return json.dumps(
            {
                "scores": {d.name: 3 if correct else 4 for d in RUBRIC.dimensions},
                "veto": {v.name: not correct and v.name == VETO for v in RUBRIC.veto_checks},
            }
        )


async def _predictions(
    frozen, spec, profile_id, rubric_id, owner, panel, examples, local, *, ws, key
):
    result = await issue_panel_predictions(
        workspace_id=ws,
        signing_key=key,
        judge=AnswerQualityJudge(frozen, local),
        scorer=spec,
        profile_id=profile_id,
        rubric_version_id=rubric_id,
        language="en",
        samples=examples,
        assigned_panel=panel,
        creator_id=owner,
        authorized_synthetic=True,
        deidentified=True,
    )
    n = len(examples)
    assert (result.attempted, result.completed, result.failed) == (n, n, 0)
    assert sorted(local.seen) == sorted(
        (s["prompt"], s["answer"], s["reference"]) for s in examples
    )
    assert set(result.digests) == {s["key"] for s in examples}
    assert len(set(result.digests.values())) == n
    body = result.payload.model_dump(mode="json", exclude_none=True)
    origin = body["prediction_origin"]
    assert origin["judge_identity_hash"] == frozen.identity_hash
    assert origin["evidence_hash"] == canonical_json_hash(result.digests)
    assert re.fullmatch("[0-9a-f]{128}", origin["signature"])
    assert body["prompt_version"] == calibration_prompt_version(spec)
    assert body["opaque_keys"] and "model_profile_id" not in body
    assert {s["key"]: s["prediction"] for s in body["samples"]} == {
        s["key"]: _recount(s) for s in examples
    }
    return body


def _recount(item):
    # The seats use the actual packet, not the imported predictions or a row index.
    match = re.fullmatch(r"Shipment \d+: count items in (\d+) boxes of (\d+)\.", item["prompt"])
    assert match
    boxes, units = map(int, match.groups())
    expected = f"Item count: {sum([units] * boxes)}"
    assert item["reference"] == expected
    return "PASS" if item["answer"] == expected else "REJECT"


async def _ballot(r, actor, stage, examples=(), *, mistaken=None):
    data = await r.request(actor, PACKET)
    assert set(data) == {"stage", "packet_id", "rubric", "samples"}
    assert data["stage"] == stage and data["rubric"] == _rubric()
    assert re.fullmatch("[0-9a-f]{64}", data["packet_id"])
    by_prompt = {s["prompt"]: s for s in examples}
    labels = {}
    for item in data["samples"]:
        assert set(item) == {"slot", "prompt", "answer", "reference"}
        source = by_prompt.pop(item["prompt"])
        assert (item["answer"], item["reference"]) == (source["answer"], source["reference"])
        slot = item["slot"]
        assert re.fullmatch("[0-9a-f]{64}", slot) and slot not in labels
        label = _recount(item)
        if item["prompt"] == mistaken:
            assert label == "REJECT"
            label = "PASS"
        labels[slot] = label
    assert not by_prompt and len(labels) == len(examples)
    return {"packet_id": data["packet_id"], "labels": labels}


async def _adjudicate(factory, r, body, examples):
    dispute = examples[1]
    a = await _ballot(r, r.a, "REVIEW", examples, mistaken=dispute["prompt"])
    b = await _ballot(r, r.b, "REVIEW", examples)
    assert a["packet_id"] != b["packet_id"]
    assert set(a["labels"]).isdisjoint(b["labels"])
    for actor in (r.owner, r.judge):
        await _ballot(r, actor, "WAIT")
        await r.request(actor, PACKET, body=a, status=409)
    await r.request(r.viewer, PACKET, status=403)
    await r.request(r.org_only, PACKET, status=404)
    await r.request(r.owner, PACKET, workspace=r.sibling, status=404)
    await r.request(r.b, PACKET, body=a, status=409)
    before = (await e7._row(factory, r)).review_set
    keys = {s["prompt"]: s["key"] for s in before["samples"]}
    assert set(keys.values()).isdisjoint(s["key"] for s in examples)
    gold = {keys[s["prompt"]]: _recount(s) for s in examples}
    disputed = keys[dispute["prompt"]]
    await r.request(r.a, "/reviews", body={"labels": gold}, status=409)
    assert (await r.request(r.owner))["review_count"] == 0

    receipts = {str(r.a): await e7._cast(r, factory, r.a, a)}
    await _ballot(r, r.judge, "WAIT")
    assert await _ballot(r, r.b, "REVIEW", examples) == b
    receipts[str(r.b)] = await e7._cast(r, factory, r.b, b)
    pending = await r.request(r.judge)
    e7._anonymous(pending, r, body)
    assert pending["status"] == "LABELING" and pending["review_count"] == 2
    assert pending["report_hash"] is None and not pending["metrics"]
    await r.request(r.judge, "/adjudicate", body={"labels": {disputed: "REJECT"}}, status=409)
    final = await _ballot(r, r.judge, "RESOLVE", [dispute])
    for actor in (r.owner, r.a, r.b):
        await _ballot(r, actor, "WAIT")
        await r.request(actor, PACKET, body=final, status=409)
    receipts[str(r.judge)] = await e7._cast(r, factory, r.judge, final)

    row = await e7._row(factory, r)
    data = row.review_set
    assert data["creator"] == str(r.owner) and data["adjudicator"] == str(r.judge)
    assert e7._seats(data["assigned_panel"]) == e7._seats(body["assigned_panel"])
    assert data["ballot_receipts"] == receipts and validate_assignment(row)
    assert data["reviews"] == {str(r.a): {**gold, disputed: "PASS"}, str(r.b): gold}
    assert data["resolutions"] == {disputed: "REJECT"} and data["gold"] == gold
    assert data["families"] == {keys[s["prompt"]]: s["family_id"] for s in examples}
    assert row.human_labels_version == canonical_json_hash(gold)
    assert row.status == row.metrics["admission"]["status"] == "CALIBRATED"
    assert row.activated_at and row.next_check_at == row.activated_at + timedelta(days=30)
    assert row.report_hash == report_hash(row)
    assert row.judge_config["prompt_version"] == body["prompt_version"]
    assert not {"execution_hash", "assigned_panel", "prediction_origin"}.intersection(
        row.judge_config
    )
    assert data.get("prediction_origin") == body.get("prediction_origin")
    detail = await r.request(r.owner)
    e7._anonymous(detail, r, body)
    assert detail["status"] == "CALIBRATED" and detail["id"] == str(row.id)
    assert detail["report_hash"] == row.report_hash

    n = len(examples)
    assert row.metrics["reviewer_agreement"] == pytest.approx((n - 1) / n)
    diag = await r.request(r.owner, e7.RELIABILITY)
    assert "prediction_origin" not in detail and "prediction_origin" not in diag
    stats = diag["panel_reliability"]
    assert stats["source"] == "DECLARED_PANEL"
    assert (stats["items"], stats["families"], stats["votes"]) == (n, n, 2 * n)
    pair = diag["review_overlap"]["HOLDOUT"]["reviewer_a_vs_b"]
    chance = (2 + (n - 2) * (n - 1)) / n**2
    kappa = ((n - 1) / n - chance) / (1 - chance)
    assert pair["paired"] == n and pair["cohen_kappa"] == pytest.approx(kappa)
    assert kappa > 0.6
    errors = row.metrics["family_error_pass_diagnostics"]
    assert (errors["reject_count"], errors["error_pass_count"]) == (n - 1, 0)
    assert errors["upper_95"] == pytest.approx(1 - 0.05 ** (1 / (n - 1)))
    return row


async def _post(client, path, payload=None, *, status=201, code=None):
    response = await client.post(path, json=payload)
    assert response.status_code == status, response.text
    data = response.json()
    if code:
        assert data["error"]["code"] == code
    return data


async def _reject_replays(client, other_manager, root, body, frozen, examples, owner, sibling, key):
    # Do this before ANY successful import so cross-batch overlap cannot mask a bad signature.
    runs = root + "/calibration-runs"
    spec = _scorer(frozen)
    other_profile = await _post(
        client,
        root + "/profiles",
        {"name": "Other synthetic target", "domain": "synthetic", "config": {"scorers": [spec]}},
    )
    other_rubric = await _post(
        client,
        root + "/calibration-rubrics",
        dict(_rubric(), version=str(RUBRIC.rubric_version + 1)),
    )

    async def reject(actor, payload):
        for path in (runs + "/preview", runs):
            await _post(actor, path, payload, status=422, code="EVALUATION_CALIBRATION_INVALID")

    first, *rest = body["samples"]
    flipped = "REJECT" if first["prediction"] == "PASS" else "PASS"
    for altered in (
        dict(body, samples=[dict(first, prediction=flipped), *rest]),
        dict(body, samples=[dict(first, family_id="other-consignment"), *rest]),
        dict(body, rubric_version_id=other_rubric["id"]),
        dict(body, profile_id=other_profile["profile_id"]),
        dict(body, scorer_id="other-semantic"),
        dict(body, prediction_origin=dict(body["prediction_origin"], evidence_hash="0" * 64)),
    ):
        await reject(client, altered)
    # The second manager is authorized but was not named as creator by the issuer.
    await reject(other_manager, body)

    # Issue the identical input under a different workspace. Submit it to the
    # original workspace, where every target exists and this same key is trusted.
    foreign = await _predictions(
        frozen,
        spec,
        body["profile_id"],
        body["rubric_version_id"],
        owner,
        body["assigned_panel"],
        examples,
        _LocalJudgeClient(),
        ws=sibling,
        key=key,
    )
    foreign_origin = foreign.pop("prediction_origin")
    assert foreign == {k: v for k, v in body.items() if k != "prediction_origin"}
    assert foreign_origin["signature"] != body["prediction_origin"]["signature"]
    await reject(client, dict(foreign, prediction_origin=foreign_origin))
    listed = await client.get(runs)
    assert listed.status_code == 200 and listed.json() == []


async def _history(factory, ws):
    # Read the entire source workspace from a fresh session, not cached ORM instances.
    snapshot = {}
    async with factory() as session:
        for model in (
            EvaluationExperiment,
            EvaluationExperimentRun,
            EvaluationExperimentVariant,
            EvaluationDatasetItem,
            EvaluationExperimentCaseResult,
            EvaluationEvidenceRecord,
            EvaluationMetricResult,
            EvaluationMetricSnapshot,
        ):
            query = select(model.__table__).where(model.workspace_id == ws).order_by(model.id)
            snapshot[model] = [dict(row) for row in (await session.execute(query)).mappings()]
        for model in (EvaluationExperimentHoldoutExposure, EvaluationHoldoutAnswerGrant):
            assert await session.scalar(select(model).where(model.workspace_id == ws)) is None
    return snapshot


def _source(snapshot, run_id, case):
    (run,) = snapshot[EvaluationExperimentRun]
    (experiment,) = snapshot[EvaluationExperiment]
    (trial,) = snapshot[EvaluationExperimentCaseResult]
    assert run["id"] == run_id and run["experiment_id"] == experiment["id"]
    assert run["status"] == "SUCCEEDED" and run["split"] == "DEV"
    assert run["profile_version_id"] is None and run["execution_policy_version_id"]
    assert trial["id"] == case.id and trial["experiment_run_id"] == run_id
    frozen = judge_profile_from_manifest(experiment["evaluator_manifest"])
    assert frozen and frozen.algorithm_version == "jv2" and frozen.rubric == RUBRIC
    verdict = trial["observation"][JUDGE_OBSERVATION_KEY]
    assert verdict["judge_identity_hash"] == frozen.identity_hash
    assert verdict["vetoed"] is True and verdict["score"] == 0
    records = [r for r in snapshot[EvaluationEvidenceRecord] if r["experiment_run_id"] == run_id]
    assert any(r["kind"] == "MODEL_ATTEMPT" and r["case_result_id"] == case.id for r in records)
    assert all(r["payload_hash"] == canonical_json_hash(r["payload_safe_json"]) for r in records)
    digest = canonical_json_hash(
        sorted(
            (
                {"id": str(r["id"]), "kind": r["kind"], "payload_hash": r["payload_hash"]}
                for r in records
            ),
            key=lambda row: row["id"],
        )
    )
    return frozen, digest


def _check_rescore(done, case, published, requirements, evidence_hash, spec):
    assert done["state"] == "COMPLETED"
    metrics = done["metrics_snapshot"]
    for saved in (done, metrics):
        assert saved["profile_version_id"] == published["id"]
        assert saved["profile_hash"] == published["profile_hash"]
        assert saved["evidence_snapshot_hash"] == evidence_hash
    assert metrics["evidence_requirements_hash"] == canonical_json_hash(requirements)
    assert metrics["case_count"] == metrics["scored_trial_count"] == 1
    assert metrics["task_success_count"] == 0
    (trial,) = metrics["trial_snapshot"]["trials"]
    assert trial["case_result_id"] == str(case.id)
    assert trial["dataset_item_id"] == str(case.dataset_item_id)
    assert trial["variant_id"] == str(case.experiment_variant_id)
    assert trial["repetition_index"] == case.repetition_index
    assert (trial["execution_status"], trial["task_success"]) == ("SUCCEEDED", "FAIL")
    (score,) = trial["scorers"]
    assert score["scorer_id"] == spec["id"] and score["type"] == "SEMANTIC_JUDGE"
    assert (score["version"], score["role"]) == ("v2", "REQUIRED")
    assert score["scorer_config_hash"] == calibration_prompt_version(spec).split(":")[1]
    assert (score["status"], score["value"], score["min_score"]) == ("FAIL", 0, 0.75)


async def _rescore(client, root, factory, r, case, published, requirements, evidence_hash, spec):
    url = f"{root}/experiment-runs/{case.experiment_run_id}/scoring-runs"
    target = {"profile_version_id": published["id"], "execute": False}
    async with strict.api._client(r.app, r.viewer, r.settings) as viewer:
        await _post(viewer, url, target, status=403, code="FORBIDDEN")
    queued = await _post(client, url, target)
    assert queued["state"] == "PENDING" and queued["metrics_snapshot"] == {}
    assert queued["profile_version_id"] == published["id"]
    assert queued["profile_hash"] == published["profile_hash"]
    assert queued["evidence_snapshot_hash"] == evidence_hash
    previous = None
    for _ in range(2):
        # Run the real executor in-process. Never enqueue a job or ask a judge to regenerate.
        async with factory() as session:
            result = await ScoringRunService(session).execute_rescore(
                workspace_id=r.workspace, scoring_run_id=UUID(queued["id"])
            )
            assert result.state == "COMPLETED"
            assert result.source_experiment_run_id == case.experiment_run_id
            await session.commit()
        response = await client.get(f"{root}/scoring-runs/{queued['id']}/status")
        assert response.status_code == 200, response.text
        done = response.json()
        assert done["id"] == queued["id"] and done["revision"] == queued["revision"]
        _check_rescore(done, case, published, requirements, evidence_hash, spec)
        if previous is not None:
            assert done["metrics_snapshot"] == previous
        previous = done["metrics_snapshot"]


def _scorer(frozen):
    return {
        "id": "semantic",
        "type": "SEMANTIC_JUDGE",
        "version": "v2",
        "role": "REQUIRED",
        "judge_identity_hash": frozen.identity_hash,
        "min_score": 0.75,
    }


async def _publish(client, root, factory, r, first, frozen, report, negatives, *, signed):
    spec = _scorer(frozen)
    policy = strict_policy("HIGH", mode="strict-v2")
    assert policy["min_negative_families"] == 59 and policy["max_family_upper_95"] == 0.05
    assert policy["min_holdout_reviewer_kappa"] == 0.6 and policy["require_holdout_reference"]
    binding = {"report_id": str(report.id), "report_hash": report.report_hash}
    requirements = {"semantic_confidence": policy, "semantic_calibrations": {spec["id"]: binding}}

    async def revise(scorer, evidence):
        draft = await _post(
            client,
            f"{root}/profiles/{first['profile_id']}/versions",
            {"config": {"scorers": [scorer]}, "evidence_requirements": evidence},
        )
        assert draft["status"] == "DRAFT" and draft["profile_id"] == first["profile_id"]
        return draft, f"{root}/profiles/versions/{draft['id']}/publish"

    second, url = await revise(spec, requirements)
    assert second["revision"] == 2 and second["profile_hash"] != first["profile_hash"]
    async with strict.api._client(r.app, r.viewer, r.settings) as viewer:
        await _post(viewer, url, status=403, code="FORBIDDEN")
    upper = report.metrics["family_error_pass_diagnostics"]["upper_95"]
    if negatives == 58 or not signed:
        if negatives == 58:
            assert signed and upper > 0.05
            await _post(client, url, status=409, code="EVALUATION_CALIBRATION_INSUFFICIENT")
        else:
            # Exact same statistical support as the positive case. A practice
            # report alone cannot authorize a REQUIRED scorer.
            assert negatives == 59 and upper < 0.05
            await _post(client, url, status=409, code=REQUIRED)
        async with factory() as session:
            saved = await session.get(EvaluationProfileVersion, UUID(second["id"]))
            assert saved.status == "DRAFT" and saved.published_at is None
        return None

    assert negatives == 59 and upper < 0.05
    # Recheck trust at publication, even if the import and adjudication succeeded.
    with pytest.MonkeyPatch.context() as untrusted:
        untrusted.delenv(PUBLIC_KEYS)
        await _post(client, url, status=409, code=REQUIRED)
    published = await _post(client, url, status=200)
    assert published["status"] == "PUBLISHED" and published["published_at"]
    assert all(published[k] == second[k] for k in ("id", "profile_id", "profile_hash", "revision"))

    # A report cannot follow an edited rubric, different cutoff or unguarded revision.
    changed = replace(frozen, rubric=replace(RUBRIC, rubric_version=RUBRIC.rubric_version + 1))
    assert changed.identity_hash != frozen.identity_hash
    rejected = [first]
    for scorer, evidence in (
        (_scorer(changed), requirements),
        (dict(spec, min_score=0.8), requirements),
        (spec, {"semantic_calibrations": requirements["semantic_calibrations"]}),
        (
            spec,
            dict(
                requirements,
                semantic_calibrations={spec["id"]: dict(binding, report_hash="0" * 64)},
            ),
        ),
    ):
        bad, bad_url = await revise(scorer, evidence)
        await _post(client, bad_url, status=409, code=REQUIRED)
        rejected.append(bad)
    async with factory() as session:
        for draft in rejected:
            saved = await session.get(EvaluationProfileVersion, UUID(draft["id"]))
            assert saved.status == "DRAFT" and saved.published_at is None
        active = await session.get(EvaluationProfileVersion, UUID(published["id"]))
        assert active.status == "PUBLISHED" and active.evidence_requirements == requirements
        assert active.profile_hash == published["profile_hash"]
        # Keep the published revision intact. A different source rubric must also
        # fail the execution gate, even with the original valid report reference.
        with pytest.raises(AgentHubError) as refused:
            await require_calibrated_scorers(
                session, active, manifest=default_evaluator_manifest(changed)
            )
        assert (refused.value.status_code, refused.value.code) == (409, REQUIRED)
    return published, requirements


@pytest.mark.parametrize(
    ("negatives", "origin"),
    [
        pytest.param(58, "signed", id="below-high"),
        pytest.param(59, "signed", id="minimum-high"),
        pytest.param(59, "stripped", id="practice-with-trust"),
        pytest.param(59, "unconfigured", id="practice-without-trust"),
    ],
)
async def test_strict_assigned_panel_to_explicit_v2_rescore(
    db_factory, monkeypatch, negatives, origin
):
    def no_gateway(*args, **kwargs):
        pytest.fail("only the synthetic DEV driver and in-process panel client are allowed")

    for method in ("generate", "generate_resolved", "stream", "stream_resolved"):
        monkeypatch.setattr(ModelGatewayService, method, no_gateway)
    app, settings, base, run_id, case, calls = await strict.execute_judged_case(
        db_factory, monkeypatch, RUBRIC, VETO
    )
    ws, owner = base["workspace_id"], base["user"].id
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        PUBLIC_KEYS, json.dumps({str(ws): key.public_key().public_bytes_raw().hex()})
    )
    before = await _history(db_factory, ws)
    frozen, evidence_hash = _source(before, run_id, case)
    assert len(calls) == 2
    a, b, judge, viewer, org_only = await e4.blind._participants(db_factory, base)
    assert len({owner, a, b, judge}) == 4
    async with db_factory() as session:
        other = Workspace(
            organization_id=base["organization_id"], name=f"panel-control-{uuid4().hex}"
        )
        session.add(other)
        await session.flush()
        sibling = other.id
        await session.commit()
    local = _LocalJudgeClient()
    examples = _examples(negatives)
    root = f"/api/v1/workspaces/{ws}/evaluation"
    async with strict.api._client(app, owner, settings) as client:
        rubric = await _post(client, root + "/calibration-rubrics", _rubric())
        spec = _scorer(frozen)
        first = await _post(
            client,
            root + "/profiles",
            {
                "name": "Synthetic strict panel",
                "domain": "synthetic",
                "config": {"scorers": [spec]},
            },
        )
        assert first["status"] == "DRAFT" and first["revision"] == 1
        await _post(
            client, f"{root}/profiles/versions/{first['id']}/publish", status=409, code=REQUIRED
        )
        panel = {
            "reviewers": [e7._seat(a), e7._seat(b)],
            "adjudicator": e7._seat(judge),
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        }
        body = await _predictions(
            frozen,
            spec,
            first["profile_id"],
            rubric["id"],
            owner,
            panel,
            examples,
            local,
            ws=ws,
            key=key,
        )
        signed = origin == "signed"
        if not signed:
            del body["prediction_origin"]
        if origin == "unconfigured":
            monkeypatch.delenv(PUBLIC_KEYS)
        runs = root + "/calibration-runs"
        async with strict.api._client(app, viewer, settings) as outsider:
            await _post(outsider, runs, body, status=403)
        for invalid in (owner, viewer):
            bad_panel = dict(body["assigned_panel"], adjudicator=e7._seat(invalid))
            await _post(client, runs, dict(body, assigned_panel=bad_panel), status=422)
        preview = await _post(client, runs + "/preview", body, status=200)
        assert preview["route"] == ("SIGNED_OFFLINE_V2" if signed else "OFFLINE_V2_FORMAT")
        assert preview["minimum_negative_families"] == {"HIGH": 59, "CRITICAL": 149}
        assert (
            preview["sample_count"]
            == preview["holdout_count"]
            == preview["holdout_families"]
            == len(examples)
        )
        if signed and negatives == 59:
            manager = (await e4.blind._participants(db_factory, base))[0]
            async with strict.api._client(app, manager, settings) as other_manager:
                await _reject_replays(
                    client, other_manager, root, body, frozen, examples, owner, sibling, key
                )
        created = await _post(client, runs, body)
        assert "prediction_origin" not in created
        r = e4.Review(
            app,
            settings,
            owner,
            a,
            b,
            judge,
            viewer,
            org_only,
            ws,
            sibling,
            UUID(created["id"]),
            body["samples"],
        )
        e7._anonymous(created, r, body)
        report = await _adjudicate(db_factory, r, body, examples)
        bound = await _publish(
            client, root, db_factory, r, first, frozen, report, negatives, signed=signed
        )
        if signed and negatives == 59:
            published, requirements = bound
            await _post(
                client,
                f"{root}/experiment-runs/{run_id}/scoring-runs",
                {"profile_version_id": first["id"], "execute": False},
                status=409,
                code="EVALUATION_PROFILE_NOT_PUBLISHED",
            )
            await _rescore(
                client, root, db_factory, r, case, published, requirements, evidence_hash, spec
            )
        else:
            assert bound is None
    saved = await e7._row(db_factory, r)
    assert saved.review_set == report.review_set
    assert report_hash(saved) == saved.report_hash == report.report_hash
    assert len(calls) == 2 and len(local.seen) == len(examples)
    assert await _history(db_factory, ws) == before
