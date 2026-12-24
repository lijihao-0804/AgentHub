"""Assigned panel preflight and live ballot authorization through ASGI and isolated PG."""

import json
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text, update

from apps.api.routes import judge_calibration as routes
from packages.control_plane.models import User, Workspace, WorkspaceMembership
from packages.evaluation.calibration import prediction
from packages.evaluation.calibration.models import JudgeCalibrationRun
from packages.evaluation.models import (
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationHoldoutAnswerGrant,
)
from packages.model_gateway.credentials import (
    ProviderCredentialCipher,
    encrypt_provider_credential_secret,
)
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.models import ModelProfile, ProviderCredential
from tests.integration import test_e4_review_isolation as e4
from tests.integration import test_e7_assigned_review as e7

db_factory = e7.db_factory
migrated_database = e7.migrated_database
review = e7.review
proposal = e7.proposal
pytestmark = e7.pytestmark

V2 = "answer-quality-v2:"
DIGEST = "0123456789abcdef" * 4


@pytest.fixture(autouse=True)
def _no_generation(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Panel preflight and voting must never execute a model")

    for method in ("generate", "generate_resolved", "stream", "stream_resolved"):
        monkeypatch.setattr(ModelGatewayService, method, forbidden)


async def _state(factory, r):
    """Read committed state in a fresh session, including the sibling workspace."""
    workspaces = (r.workspace, r.sibling)
    async with factory() as session:
        rows = await session.execute(
            select(JudgeCalibrationRun.__table__)
            .where(JudgeCalibrationRun.workspace_id.in_(workspaces))
            .order_by(JudgeCalibrationRun.id)
        )
        for model in (
            EvaluationExperimentHoldoutExposure,
            EvaluationHoldoutAnswerGrant,
            EvaluationExperimentRun,
        ):
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.workspace_id.in_(workspaces))
                )
                == 0
            )
        return rows.all()


def _redacted(result, r, body):
    raw = json.dumps(result, ensure_ascii=False)
    private = [
        *(str(actor) for actor in (r.owner, r.a, r.b, r.judge, r.viewer, r.org_only)),
        body["profile_id"],
        body["rubric_version_id"],
        body["model"],
        body["prompt_version"],
    ]
    if "model_profile_id" in body:
        private.append(body["model_profile_id"])
    if panel := body.get("assigned_panel"):
        for seat in e7._seats(panel):
            private.extend(seat.values())
    for sample in body["samples"]:
        private.extend(
            sample[k] for k in ("key", "family_id", "prompt", "reference") if k in sample
        )
        private.extend(json.dumps(sample[k]) for k in ("answer", "prediction"))
    assert all(value not in raw for value in private)


@pytest.fixture
def preview(review, db_factory):
    async def post(
        body, *, actor=None, workspace=None, status=200, route="OTHER_FORMAT", families=3
    ):
        r = review
        before = await _state(db_factory, r)
        root = f"/api/v1/workspaces/{workspace or r.workspace}/evaluation/calibration-runs"
        async with e4._client(r.app, actor or r.owner, r.settings) as client:
            response = await client.post(root + "/preview", json=body)
        assert await _state(db_factory, r) == before
        assert response.status_code == status
        result = response.json()
        _redacted(result, r, body)
        if status != 200:
            assert "error" in result
            return result["error"]

        expiry = result["expires_at"]
        assert isinstance(expiry, str)
        assert datetime.fromisoformat(expiry) == datetime.fromisoformat(
            body["assigned_panel"]["expires_at"]
        )
        assert result == {
            "sample_count": len(body["samples"]),
            "holdout_count": sum(s["split"] == "HOLDOUT" for s in body["samples"]),
            "holdout_families": families,
            "expires_at": expiry,
            "route": route,
            "minimum_negative_families": {"HIGH": 59, "CRITICAL": 149},
        }
        for key in ("sample_count", "holdout_count", "holdout_families"):
            assert type(result[key]) is int
        assert all(type(n) is int for n in result["minimum_negative_families"].values())
        return result

    return post


async def test_preview_counts_distinct_holdout_families_and_does_not_reserve(
    review, proposal, preview
):
    first, second = proposal["samples"][:2]
    second.update(
        prompt=first["prompt"], reference=first["reference"], family_id=first["family_id"].upper()
    )
    assert first["answer"] != second["answer"]
    proposal["samples"][-1]["answer"] = f"private-answer-{uuid4().hex}"
    initial = await preview(proposal, families=2)
    assert await preview(proposal, families=2) == initial
    # Two independent holdouts and one DEV item with a different family.
    await preview(dict(proposal, samples=proposal["samples"][1:]), families=2)
    created = await e7._create(review, proposal)
    assert (await created.request(created.owner))["review_count"] == 0
    assert len(await review.request(review.owner, "/")) == 2


async def test_preview_v2_requires_the_entire_lowercase_digest(preview, proposal):
    await preview(dict(proposal, prompt_version=V2 + DIGEST), route="OFFLINE_V2_FORMAT")
    for version in (
        V2,
        V2 + DIGEST[:-1],
        V2 + DIGEST + "0",
        V2 + DIGEST.upper(),
        V2 + DIGEST[:-1] + "g",
        "x" + V2 + DIGEST,
        V2.upper() + DIGEST,
        prediction.PROMPT_VERSION,
    ):
        await preview(dict(proposal, prompt_version=version))


async def test_preview_validates_worker_identity_without_execution(
    review, proposal, preview, db_factory, monkeypatch
):
    # Only the encryption key is test-local. Exercise the real DB lookup, profile
    # resolver, workspace permissions and execution identity checks on both routes.
    cipher = ProviderCredentialCipher(Fernet.generate_key())
    monkeypatch.setattr(
        ProviderCredentialCipher, "from_settings", classmethod(lambda cls, settings=None: cipher)
    )
    credential_id, profile_id = uuid4(), uuid4()
    async with db_factory() as session:
        credential = ProviderCredential(
            id=credential_id,
            workspace_id=review.workspace,
            provider="openai",
            name="synthetic-preview",
            base_url="https://preview.invalid/v1",
        )
        encrypt_provider_credential_secret(credential, "unusable-test-placeholder", cipher=cipher)
        session.add(credential)
        await session.flush()
        session.add(
            ModelProfile(
                id=profile_id,
                workspace_id=review.workspace,
                provider_credential_id=credential_id,
                model=proposal["model"],
                max_tokens=64,
                timeout_seconds=5,
                capabilities={"max_context_tokens": 8192},
            )
        )
        await session.commit()

    bound = dict(
        proposal, model_profile_id=str(profile_id), prompt_version=prediction.PROMPT_VERSION
    )
    for bad in (
        dict(bound, model_profile_id=str(uuid4())),
        dict(bound, model="wrong-model"),
        dict(bound, prompt_version=V2 + DIGEST),
    ):
        error = await preview(bad, status=409)
        assert error["code"] == "CALIBRATION_BINDING_INVALID"
    await preview(bound, route="BOUND_WORKER")
    async with db_factory() as session:
        await session.execute(
            update(ProviderCredential)
            .where(ProviderCredential.id == credential_id)
            .values(enabled=False)
        )
        await session.commit()
    await preview(bound, status=409)
    before = await _state(db_factory, review)
    denied = await review.request(review.owner, "/", body=bound, status=409)
    assert denied["error"]["code"] == "CALIBRATION_BINDING_INVALID"
    _redacted(denied, review, bound)
    assert await _state(db_factory, review) == before


async def test_preview_requires_current_distinct_appointments(
    preview, proposal, review, db_factory
):
    missing = deepcopy(proposal)
    del missing["assigned_panel"]
    await preview(missing, status=422)
    await preview(dict(proposal, assigned_panel=None), status=422)
    panel = proposal["assigned_panel"]
    for expiry in ("2001-01-01T00:00:00Z", "2099-01-01T00:00:00"):
        await preview(dict(proposal, assigned_panel=dict(panel, expires_at=expiry)), status=422)
    for field in ("actor_id", "person_hash", "qualification_hash"):
        for position in (1, 2):
            body = deepcopy(proposal)
            seats = e7._seats(body["assigned_panel"])
            seats[position][field] = seats[0][field]
            await preview(body, status=422)
    errors = set()
    for actor in (review.viewer, review.org_only, review.owner, uuid4()):
        body = deepcopy(proposal)
        body["assigned_panel"]["reviewers"][0]["actor_id"] = str(actor)
        error = await preview(body, status=422)
        errors.add((error["code"], error["message"]))
    async with db_factory() as session:
        (await session.get(User, review.judge)).is_active = False
        await session.commit()
    error = await preview(proposal, status=422)
    assert errors == {(error["code"], error["message"])}


async def test_preview_rejects_split_and_normalized_population_conflicts(preview, proposal):
    for change in ("mixed_split", "cross_family", "duplicate_pair", "no_family", "no_reference"):
        body = deepcopy(proposal)
        first, second, _, dev = body["samples"]
        if change == "mixed_split":
            dev["family_id"] = first["family_id"].upper()
        elif change == "cross_family":
            second["prompt"] = first["prompt"].upper()
        elif change == "duplicate_pair":
            second.update(
                family_id=first["family_id"], prompt=first["prompt"].upper(), answer=first["answer"]
            )
        elif change == "no_family":
            del dev["family_id"]
        else:
            del dev["reference"]
        await preview(body, status=422)
    await preview(dict(proposal, opaque_keys=False), status=422)


async def test_preview_requires_local_manager_panel_and_targets(
    review, proposal, preview, db_factory
):
    r = review
    await preview(proposal, actor=r.viewer, status=403)
    await preview(proposal, actor=r.org_only, status=404)
    async with db_factory() as session:
        org = (await session.get(Workspace, r.workspace)).organization_id
        for actor in (r.a, r.b, r.judge, r.org_only):
            session.add(
                WorkspaceMembership(
                    organization_id=org, workspace_id=r.sibling, user_id=actor, role="DEVELOPER"
                )
            )
        await session.commit()
    # Owner and all three nominees are eligible here, but the targets belong to primary.
    await preview(proposal, workspace=r.sibling, status=404)
    assert await r.request(r.org_only, "/", workspace=r.sibling) == []
    foreign = deepcopy(proposal)
    foreign["assigned_panel"]["adjudicator"]["actor_id"] = str(r.org_only)
    await preview(foreign, status=422)
    for field in ("profile_id", "rubric_version_id"):
        await preview(dict(proposal, **{field: str(uuid4())}), status=404)


async def _demote(factory, workspace_id, actor):
    async with factory() as other:
        await other.execute(text("SET LOCAL lock_timeout = '2s'"))
        member = await other.get(WorkspaceMembership, (workspace_id, actor))
        assert member.role == "DEVELOPER"
        member.role = "VIEWER"
        await other.commit()


@pytest.mark.parametrize("demoted", ["reviewer", "manager"])
async def test_preview_is_not_a_grant_to_create_after_demotion(
    review, proposal, preview, db_factory, demoted
):
    actor, target, status = review.owner, review.a, 422
    if demoted == "manager":
        # The org owner retains implicit permissions, so use a workspace-only manager.
        actor = target = review.viewer
        status = 403
        async with db_factory() as session:
            member = await session.get(WorkspaceMembership, (review.workspace, actor))
            member.role = "DEVELOPER"
            await session.commit()
    await preview(proposal, actor=actor)
    await _demote(db_factory, review.workspace, target)
    before = await _state(db_factory, review)
    denied = await review.request(actor, "/", body=proposal, status=status)
    _redacted(denied, review, proposal)
    assert await _state(db_factory, review) == before
    await preview(proposal, actor=actor, status=status)


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_blind_packet_rechecks_manager_after_dependency_authorization(
    review, proposal, db_factory, monkeypatch, method
):
    r = await e7._create(review, proposal)
    body = None
    if method == "POST":
        labels = {s["key"]: s["prediction"] for s in r.samples}
        body = e4._submission(await e4._packet(r, r.a, "REVIEW", labels), labels)
    before = (await e7._row(db_factory, r)).review_set
    original = routes.lock_panel_manager
    calls = []

    async def demote_before_lock(session, workspace_id, actor):
        assert (workspace_id, actor) == (r.workspace, r.a)
        calls.append(actor)
        await _demote(db_factory, workspace_id, actor)
        return await original(session, workspace_id, actor)

    monkeypatch.setattr(routes, "lock_panel_manager", demote_before_lock)
    denied = await r.request(r.a, e4._PACKET, body=body, status=403)
    assert calls == [r.a]
    _redacted(denied, r, proposal)
    if body:
        assert body["packet_id"] not in json.dumps(denied)
    async with db_factory() as session:
        assert (await session.get(WorkspaceMembership, (r.workspace, r.a))).role == "VIEWER"
    after = await e7._row(db_factory, r)
    assert after.review_set == before
    assert after.review_set["reviews"] == after.review_set["ballot_receipts"] == {}
    assert (await r.request(r.owner))["review_count"] == 0


async def test_duplicate_json_is_never_a_preview_create_or_vote(review, proposal, db_factory):
    r = review
    root = f"/api/v1/workspaces/{r.workspace}/evaluation/calibration-runs"
    marker = "UNREVIEWED_SHADOW"
    before = await _state(db_factory, r)
    shadow = json.dumps(proposal).replace('"answer":', f'"ans\\u0077er":"{marker}","answer":', 1)
    assert marker in shadow and json.loads(shadow) == proposal
    async with e4._client(r.app, r.owner, r.settings) as client:
        for path in (root + "/preview", root):
            response = await client.post(
                path, content=shadow, headers={"Content-Type": "application/json"}
            )
            assert response.status_code == 422
            assert marker not in response.text
    assert await _state(db_factory, r) == before
    r = await e7._create(r, proposal)
    labels = {s["key"]: s["prediction"] for s in r.samples}
    ballot = e4._submission(await e4._packet(r, r.a, "REVIEW", labels), labels)
    body = '{"labels":{},' + json.dumps(ballot)[1:]
    async with e4._client(r.app, r.a, r.settings) as client:
        response = await client.post(
            f"{root}/{r.run}/blind-packet",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
    data = (await e7._row(db_factory, r)).review_set
    assert data["reviews"] == data["ballot_receipts"] == {}
