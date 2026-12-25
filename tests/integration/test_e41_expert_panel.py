"""Four synthetic panel actors. HOLDOUT is only a generated calibration partition."""

import json
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from packages.control_plane.models import WorkspaceMembership
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.assigned import validate_assignment
from packages.evaluation.calibration.confidence import require_confidence, strict_policy
from packages.evaluation.calibration.reviews import report_hash
from packages.evaluation.judge import FrozenJudgeProfile
from packages.evaluation.scoring.models import EvaluationProfileVersion
from packages.evaluation.scoring.service import require_calibrated_scorers
from tests.integration import test_e4_review_isolation as blind
from tests.integration import test_e4_strict_panel_lifecycle as panel
from tests.integration import test_e7_assigned_review as assigned

db_factory = assigned.db_factory
migrated_database = assigned.migrated_database
review = assigned.review
proposal = assigned.proposal
pytestmark = assigned.pytestmark

HIGH = strict_policy("HIGH", mode="strict-v2")


async def _pending(factory, r, body, count):
    detail = await r.request(r.owner)
    assigned._anonymous(detail, r, body)
    assert detail["status"] == "LABELING" and detail["review_count"] == count
    assert detail["report_hash"] is None and not detail["metrics"]
    row = await assigned._row(factory, r)
    assert row.report_hash is None and row.activated_at is None
    assert len(row.review_set["ballot_receipts"]) == count
    assert not validate_assignment(row)
    with pytest.raises(AgentHubError) as denied:
        require_confidence(row, HIGH)
    assert denied.value.code == "EVALUATION_CALIBRATION_INSUFFICIENT"
    return row


@pytest.mark.parametrize("resolve", [False, True], ids=["reviewer", "adjudicator"])
async def test_revoked_workspace_eligibility_blocks_issued_ballot(
    review, proposal, db_factory, resolve
):
    r = await assigned._create(review, proposal)
    labels = {s["key"]: s["prediction"] for s in r.samples}
    if resolve:
        for actor in (r.a, r.b):
            packet = await blind._packet(r, actor, "REVIEW", labels)
            await assigned._cast(r, db_factory, actor, blind._submission(packet, labels))
        # Even unanimous reviews need the appointed adjudicator's empty ballot.
        labels = {}
    actor = r.judge if resolve else r.a
    packet = await blind._packet(r, actor, "RESOLVE" if resolve else "REVIEW", labels)
    ballot = blind._submission(packet, labels)
    count = 2 if resolve else 0
    before = await _pending(db_factory, r, proposal, count)
    async with db_factory() as session:
        member = await session.get(WorkspaceMembership, (r.workspace, actor))
        member.role = "VIEWER"
        await session.commit()
    for suffix, body in (("", None), (panel.PACKET, None), (panel.PACKET, ballot)):
        await r.request(actor, suffix, body=body, status=403)
    after = await _pending(db_factory, r, proposal, count)
    assert after.review_set == before.review_set


async def _revision(client, root, factory, profile_id, scorer, report, *, publish=False):
    evidence = {
        "semantic_confidence": HIGH,
        "semantic_calibrations": {
            scorer["id"]: {
                "report_id": str(report.id),
                # Rehashing an incomplete batch cannot produce an accepted report.
                "report_hash": report_hash(report),
            }
        },
    }
    draft = await panel._post(
        client,
        f"{root}/profiles/{profile_id}/versions",
        {"config": {"scorers": [scorer]}, "evidence_requirements": evidence},
    )
    url = f"{root}/profiles/versions/{draft['id']}/publish"
    if publish:
        await panel._post(client, url, status=200)
    else:
        await panel._post(client, url, status=409, code=panel.REQUIRED)
    async with factory() as session:
        row = await session.get(EvaluationProfileVersion, UUID(draft["id"]))
        assert row.evidence_requirements == evidence
        if publish:
            assert row.status == "PUBLISHED" and row.published_at
            await require_calibrated_scorers(session, row)
        else:
            assert row.status == "DRAFT" and row.published_at is None


async def test_signed_domain_report_requires_complete_vote_and_matching_target(
    review, proposal, db_factory, monkeypatch
):
    r = review
    assert len({r.owner, r.a, r.b, r.judge}) == 4
    frozen = FrozenJudgeProfile(
        "synthetic", "local-test", 0, 128, 5, str(uuid4()), str(uuid4()), rubric=panel.RUBRIC
    )
    scorer = panel._scorer(frozen)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        panel.PUBLIC_KEYS, json.dumps({str(r.workspace): key.public_key().public_bytes_raw().hex()})
    )
    examples = panel._examples(HIGH["min_negative_families"])
    root = f"/api/v1/workspaces/{r.workspace}/evaluation"
    async with blind._client(r.app, r.owner, r.settings) as client:
        rubric = await panel._post(client, root + "/calibration-rubrics", panel._rubric())
        profiles = {}
        for domain in ("education", "research"):
            draft = await panel._post(
                client,
                root + "/profiles",
                {"name": domain, "domain": domain, "config": {"scorers": [scorer]}},
            )
            profiles[domain] = draft["profile_id"]
        target = profiles["education"]
        body = await panel._predictions(
            frozen,
            scorer,
            target,
            rubric["id"],
            r.owner,
            proposal["assigned_panel"],
            examples,
            panel._LocalJudgeClient(),
            ws=r.workspace,
            key=key,
        )
        # Check the target and credentials before the overlap guard could mask a bad import.
        changed = deepcopy(body)
        changed["assigned_panel"]["adjudicator"]["qualification_hash"] = assigned._seat(r.judge)[
            "qualification_hash"
        ]
        for invalid in (dict(body, profile_id=profiles["research"]), changed):
            for suffix in ("/preview", ""):
                await panel._post(
                    client,
                    root + "/calibration-runs" + suffix,
                    invalid,
                    status=422,
                    code="EVALUATION_CALIBRATION_INVALID",
                )
        r = await assigned._create(r, body)
        dispute = examples[1]
        a = await panel._ballot(r, r.a, "REVIEW", examples, mistaken=dispute["prompt"])
        b = await panel._ballot(r, r.b, "REVIEW", examples)
        # Authorize the actual voter in both workspaces so RBAC cannot mask a missing run scope.
        async with db_factory() as session:
            voter = await session.get(WorkspaceMembership, (r.workspace, r.a))
            session.add(
                WorkspaceMembership(
                    workspace_id=r.sibling,
                    organization_id=voter.organization_id,
                    user_id=r.a,
                    role=voter.role,
                )
            )
            await session.commit()
        assert await r.request(r.a, "/", workspace=r.sibling) == []
        for suffix, payload in (("", None), (panel.PACKET, None), (panel.PACKET, a)):
            error = await r.request(r.a, suffix, workspace=r.sibling, body=payload, status=404)
            assert error["error"]["code"] == "EVALUATION_CALIBRATION_NOT_FOUND"
        await assigned._cast(r, db_factory, r.a, a)
        partial = dict(b, labels=dict(list(b["labels"].items())[1:]))
        await r.request(r.b, panel.PACKET, body=partial, status=409)
        pending = await _pending(db_factory, r, body, 1)
        assert pending.judge_config["domain"] == "education"
        await _revision(client, root, db_factory, target, scorer, pending)
        await assigned._cast(r, db_factory, r.b, b)
        final = await panel._ballot(r, r.judge, "RESOLVE", [dispute])
        await r.request(r.judge, panel.PACKET, body=dict(final, labels={}), status=409)
        disputed = await _pending(db_factory, r, body, 2)
        await _revision(client, root, db_factory, target, scorer, disputed)
        await assigned._cast(r, db_factory, r.judge, final)
        report = await assigned._row(db_factory, r)
        assert validate_assignment(report) and report.status == "CALIBRATED"
        assert report.report_hash == report_hash(report)
        assert list(report.review_set["resolutions"].values()) == ["REJECT"]
        assert set(report.review_set["ballot_receipts"]) == {str(r.a), str(r.b), str(r.judge)}
        await _revision(client, root, db_factory, profiles["research"], scorer, report)
        await _revision(client, root, db_factory, target, scorer, report, publish=True)
        detail = await r.request(r.owner)
        assigned._anonymous(detail, r, body)
        assert detail["report_hash"] == report.report_hash
        await r.request(r.a, workspace=r.sibling, status=404)
        assert (await assigned._row(db_factory, r)).review_set == report.review_set
