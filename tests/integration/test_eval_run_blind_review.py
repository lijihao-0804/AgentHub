"""A deliberately missed omission, adjudicated on a completed worker-produced DEV run."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.evaluation.judge import REQUIRED_FACTS_RUBRIC
from packages.evaluation.models import EvaluationExperimentRun, EvaluationRunBlindReview
from tests.integration import test_eval_strict_judge as fixture

db_factory = fixture.db_factory
migrated_database = fixture.migrated_database
pytestmark = fixture.pytestmark


async def _participants(factory, base):
    ids = []
    async with factory() as session:
        for role in ("DEVELOPER", "DEVELOPER", "DEVELOPER", "VIEWER", None):
            email = f"{uuid4().hex}@example.test"
            person = User(email=email, normalized_email=email, password_hash="unused")
            session.add(person)
            await session.flush()
            org = base["organization_id"]
            ids.append(person.id)
            session.add(
                OrganizationMembership(user_id=person.id, organization_id=org, role="MEMBER")
            )
            await session.flush()
            if role:
                session.add(
                    WorkspaceMembership(
                        user_id=person.id,
                        organization_id=org,
                        workspace_id=base["workspace_id"],
                        role=role,
                    )
                )
        await session.commit()
    return ids


def _ballot(packet, reject):
    return dict(
        packet_hash=packet["packet_hash"],
        votes=[
            dict(
                token=item["token"],
                action="PASS",
                truth="PASS",
                required_explanation="REJECT" if reject else "PASS",
            )
            for item in packet["items"]
        ],
    )


@pytest.mark.parametrize("dispute", [True, False])
async def test_production_review(db_factory, monkeypatch, dispute):
    app, settings, base, run_id, case, calls = await fixture.execute_judged_case(
        db_factory, monkeypatch, REQUIRED_FACTS_RUBRIC, None
    )
    owner = base["user"].id
    a, b, judge, viewer, other = await _participants(db_factory, base)
    root = f"/api/v1/workspaces/{base['workspace_id']}/evaluation/runs/{run_id}/blind-review"

    async def request(actor, sub="", body=None, status=200):
        async with fixture.api._client(app, actor, settings) as client:
            response = (
                await client.get(root + sub)
                if body is None
                else await client.post(root + sub, json=body)
            )
        assert response.status_code == status, response.text
        if status == 200 and sub == "/packet":
            assert response.headers["cache-control"] == "no-store"
        return response.json()

    assert (await request(owner))["can_start"]
    await request(viewer, status=403)
    config = dict(reviewers=[str(a), str(b)], adjudicator=str(judge))
    for invalid in (viewer, other, owner, a):
        await request(owner, body=dict(config, adjudicator=str(invalid)), status=422)
    assigned = await request(owner, body=config, status=201)
    assert not assigned["can_vote"] and assigned["summary"] is None
    await request(owner, body=config, status=409)
    await request(owner, "/packet", status=403)
    await request(judge, "/packet", status=403)
    first = await request(a, "/packet")
    second = await request(b, "/packet")
    assert first["packet_hash"] != second["packet_hash"]
    assert first["items"][0]["token"] != second["items"][0]["token"]
    assert set(first["items"][0]) == {"token", "prompt", "evidence", "answer"}
    assert "Check the label." in first["items"][0]["evidence"]
    assert "[REDACTED_EMAIL]" in first["items"][0]["answer"]
    for private in (
        str(case.id),
        str(run_id),
        str(owner),
        "private-stationery",
        "worker@example",
        "vetoed",
        "SATISFIED",
    ):
        assert private not in json.dumps(first)
    await request(a, "/votes", dict(_ballot(first, True), actor=str(b)), status=422)
    await request(a, "/votes", _ballot(second, True), status=409)
    await request(a, "/votes", _ballot(first, True))
    await request(a, "/votes", _ballot(first, True), status=403)

    # A change masked by display redaction still invalidates the frozen output.
    async with db_factory() as session:
        agent = await session.get(AgentRun, case.agent_run_id)
        original = agent.final_output
        agent.final_output = original.replace("worker@", "other@")
        await session.commit()
        await request(b, "/packet", status=409)
        agent.final_output = original
        await session.commit()
    state = await request(b, "/votes", _ballot(second, not dispute))
    if dispute:
        assert state["status"] == "ADJUDICATING" and state["summary"] is None
        await request(b, "/packet", status=403)
        packet = await request(judge, "/packet")
        assert len(packet["items"]) == 1 and first["packet_hash"] != packet["packet_hash"]
        await request(judge, "/votes", _ballot(first, True), status=409)
        state = await request(judge, "/votes", _ballot(packet, True))
    assert state["status"] == "COMPLETED" and state["review_count"] == 2
    assert (await request(owner)) == state
    summary = state["summary"]
    assert (summary["total"], summary["rejected"], summary["false_pass"], summary["unknown"]) == (
        1,
        1,
        1,
        0,
    )
    assert summary["axes"] == {"truth": 0, "required_explanation": 1, "action": 0}
    assert summary["family_error_pass_diagnostics"]["error_pass_count"] == 1
    assert summary["decision"] == "REJECTED" and summary["release_evidence"] is False
    await request(judge, "/packet", status=403)
    async with db_factory() as session:
        row = await session.scalar(
            select(EvaluationRunBlindReview).where(
                EvaluationRunBlindReview.experiment_run_id == run_id
            )
        )
        assert row.summary == summary and row.completed_at and bool(row.adjudication) == dispute
        stored = json.dumps([row.reviews, row.adjudication, row.summary])
        assert "marker" not in stored and "worker@example" not in stored
    assert len(calls) == 2


@pytest.mark.parametrize("assigned", [False, True], ids=["unassigned", "existing-assignment"])
async def test_external_run_blocks_native_blind_review(db_factory, monkeypatch, assigned):
    """Even a complete native matrix must not make an external run reviewable."""
    app, settings, base, run_id, _, calls = await fixture.execute_judged_case(
        db_factory, monkeypatch, REQUIRED_FACTS_RUBRIC, None
    )
    owner = base["user"].id
    a, b, judge, *_ = await _participants(db_factory, base)
    root = f"/api/v1/workspaces/{base['workspace_id']}/evaluation/runs/{run_id}/blind-review"
    config = dict(reviewers=[str(a), str(b)], adjudicator=str(judge))
    async with fixture.api._client(app, owner, settings) as client:
        assert (await client.get(root)).json()["can_start"] is True
        if assigned:
            assert (await client.post(root, json=config)).status_code == 201
    if assigned:
        async with fixture.api._client(app, a, settings) as client:
            packet = await client.get(root + "/packet")
            assert packet.status_code == 200
            ballot = _ballot(packet.json(), False)

    # Keep every native binding intact to isolate the external marker. An
    # empty JSON object is still non-NULL and must fail closed.
    request_id = uuid4()
    async with db_factory() as session:
        run = await session.get(EvaluationExperimentRun, run_id)
        run.external_request_id = request_id
        run.external_execution = {} if assigned else {"plan_hash": "a" * 64}
        await session.commit()

    def conflict(response):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "EVALUATION_BLIND_REVIEW_CONFLICT"
        assert "marker" not in response.text and "worker@example" not in response.text

    async with fixture.api._client(app, owner, settings) as client:
        status = await client.get(root)
        if assigned:
            conflict(status)
        else:
            assert status.status_code == 200
            assert status.json() == {
                "status": "NOT_STARTED",
                "can_start": False,
                "can_vote": False,
                "review_count": 0,
                "summary": None,
            }
        conflict(await client.post(root, json=config))
        conflict(await client.post(root, json=dict(config, pairwise=True)))
    if assigned:
        async with fixture.api._client(app, a, settings) as client:
            conflict(await client.get(root + "/packet"))
            conflict(await client.post(root + "/votes", json=ballot))

    async with db_factory() as session:
        run = await session.get(EvaluationExperimentRun, run_id)
        assert run.external_request_id == request_id and run.external_execution is not None
        row = await session.scalar(
            select(EvaluationRunBlindReview).where(
                EvaluationRunBlindReview.experiment_run_id == run_id
            )
        )
        if assigned:
            assert row.status == "REVIEWING" and row.reviews == {}
            assert row.summary is None and row.adjudication is None
        else:
            assert row is None
    assert len(calls) == 2
