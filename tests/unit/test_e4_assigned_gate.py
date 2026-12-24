"""Exercise admission rather than trusting a creator's panel declaration."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.ballots import Ballot, packet, submit
from packages.evaluation.calibration.reviews import CalibrationSet, ReviewService, report_hash
from packages.evaluation.calibration.service import CalibrationService
from packages.evaluation.scoring.judge_v2 import calibration_prompt_version
from packages.evaluation.scoring.service import EvaluationProfileService
from tests.unit.test_eval05_calibration import session as memory_session
from tests.unit.test_eval08_judge_v2 import setup as synthetic_judge

session = memory_session


def _seat(actor):
    return {
        "actor_id": actor,
        "person_hash": canonical_json_hash([str(actor), "person"]),
        "qualification_hash": canonical_json_hash([str(actor), "qualification"]),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("opposed", [False, True])
async def test_assigned_experts_cannot_bypass_dual_review_or_forge_receipts(session, opposed):
    _, judge, scoring = synthetic_judge()
    actor, a, b, c = [uuid4() for _ in range(4)]
    workspace = uuid4()
    first = await EvaluationProfileService(session).create_draft(
        workspace_id=workspace, created_by=actor, name="assigned gate", config=scoring
    )
    rubric = await CalibrationService(session).create_rubric(
        workspace_id=workspace,
        created_by=actor,
        name="answer-quality",
        version="1",
        dimensions={d.name: d.guidance for d in judge.rubric.dimensions},
    )
    service = ReviewService(session, workspace)
    gold = {f"batch2 question {i}": "PASS" if i % 2 else "REJECT" for i in range(120)}
    new = CalibrationSet(
        profile_id=first.profile_id,
        scorer_id="semantic",
        rubric_version_id=rubric.id,
        model=judge.profile.model,
        language="en",
        prompt_version=calibration_prompt_version(scoring["scorers"][0]),
        opaque_keys=True,
        assigned_panel={
            "reviewers": [_seat(a), _seat(b)],
            "adjudicator": _seat(c),
            "expires_at": datetime.now(UTC) + timedelta(hours=1),
        },
        samples=[
            dict(
                key=str(i),
                family_id=str(i),
                split="HOLDOUT",
                prompt=q,
                answer="response",
                reference="ref",
                prediction=v,
            )
            for i, (q, v) in enumerate(gold.items())
        ],
    )
    run = await service.create(actor, new)
    for voter in (a, b, c):
        block = packet(run, voter)
        votes = {}
        for item in block["samples"]:
            label = gold[item["prompt"]]
            if voter == b and opposed:
                label = "PASS" if label == "REJECT" else "REJECT"
            votes[item["slot"]] = label
        await submit(service, run.id, voter, Ballot(packet_id=block["packet_id"], labels=votes))
    assert run.status == "CALIBRATED"
    assert run.metrics["cohen_kappa"] == 1

    async def publish(mode):
        evidence = {
            "semantic_calibrations": {
                "semantic": {"report_id": str(run.id), "report_hash": run.report_hash}
            }
        }
        if mode:
            evidence["semantic_confidence"] = {"mode": mode, "risk": "HIGH"}
        profiles = EvaluationProfileService(session)
        version = await profiles.create_draft(
            workspace_id=workspace,
            created_by=actor,
            profile_id=new.profile_id,
            config=scoring,
            evidence_requirements=evidence,
        )
        return await profiles.publish(workspace_id=workspace, version_id=version.id)

    for weak in (None, "strict-v1"):
        with pytest.raises(AgentHubError) as refused:
            await publish(weak)
        assert refused.value.code in (
            "EVALUATION_CALIBRATION_REQUIRED",
            "EVALUATION_CALIBRATION_INSUFFICIENT",
        )
    if opposed:
        with pytest.raises(AgentHubError, match="agreement"):
            await publish("strict-v2")
        return

    await publish("strict-v2")
    changed = deepcopy(run.review_set)
    changed["ballot_receipts"][str(a)]["packet_id"] = "a" * 64
    run.review_set = changed
    run.report_hash = report_hash(run)
    await session.flush()
    with pytest.raises(AgentHubError, match="panel"):
        await publish("strict-v2")
