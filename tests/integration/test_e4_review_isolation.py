"""Calibration through real ASGI authentication, workspace RBAC and isolated PostgreSQL."""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from apps.api.app import create_app
from packages.control_plane.models import Organization, OrganizationMembership, User, Workspace
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.evaluation.calibration.models import JudgeCalibrationRun
from packages.evaluation.scoring.service import EvaluationProfileService
from tests.integration import test_eval_run_blind_review as blind
from tests.integration.test_ae10_evidence_view import _client

db_factory = blind.db_factory
migrated_database = blind.migrated_database
pytestmark = blind.pytestmark

FIRST = {"tile-10": "PASS", "tile-20": "PASS", "tile-30": "REJECT"}
SECOND = {**FIRST, "tile-20": "REJECT"}
RULING = {"tile-20": "REJECT"}


@dataclass
class Review:
    app: object
    settings: Settings
    owner: UUID
    a: UUID
    b: UUID
    judge: UUID
    viewer: UUID
    org_only: UUID
    workspace: UUID
    sibling: UUID
    run: UUID
    samples: list[dict]

    async def request(self, actor, suffix="", *, body=None, status=200, workspace=None):
        url = f"/api/v1/workspaces/{workspace or self.workspace}/evaluation/calibration-runs"
        if suffix != "/":
            url += f"/{self.run}{suffix}"
        async with _client(self.app, actor, self.settings) as client:
            response = await client.get(url) if body is None else await client.post(url, json=body)
        assert response.status_code == status, response.text
        if status >= 400:
            assert "error" in response.json()
            assert "tile-" not in response.text
        return response.json()


@pytest_asyncio.fixture
async def review(db_factory):
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    async with db_factory() as session:
        email = f"e4-{uuid4().hex}@example.test"
        user = User(email=email, normalized_email=email, password_hash="unused")
        session.add(user)
        await session.flush()
        owner = user.id
        org = Organization(name=f"e4-{uuid4().hex}", created_by=owner)
        session.add(org)
        await session.flush()
        primary = Workspace(organization_id=org.id, name="calibration")
        other = Workspace(organization_id=org.id, name="control")
        session.add_all(
            [
                OrganizationMembership(organization_id=org.id, user_id=owner, role="OWNER"),
                primary,
                other,
            ]
        )
        await session.flush()
        ws, sibling, org_id = primary.id, other.id, org.id
        draft = await EvaluationProfileService(session).create_draft(
            workspace_id=ws,
            created_by=owner,
            name="Synthetic arithmetic",
            domain="synthetic",
            config={"scorers": [{"type": "SEMANTIC_JUDGE", "id": "judge", "role": "DIAGNOSTIC"}]},
        )
        profile = str(draft.profile_id)
        await session.commit()

    people = await blind._participants(db_factory, {"organization_id": org_id, "workspace_id": ws})
    samples = [
        dict(key=key, prompt=prompt, answer=answer, prediction=prediction, split=split)
        for key, prompt, answer, prediction, split in (
            ("tile-10", "Compute 2 + 3", "5", "PASS", "HOLDOUT"),
            ("tile-20", "Compute 5 - 1", "3", "REJECT", "HOLDOUT"),
            ("tile-30", "Compute 3 + 7", "9", "PASS", "DEV"),
        )
    ]
    root = f"/api/v1/workspaces/{ws}/evaluation"
    async with _client(app, owner, settings) as client:
        rubric = await client.post(
            root + "/calibration-rubrics",
            json={"name": "arithmetic", "version": "1", "dimensions": {"value": "exact"}},
        )
        assert rubric.status_code == 201, rubric.text
        created = await client.post(
            root + "/calibration-runs",
            json={
                "profile_id": profile,
                "scorer_id": "judge",
                "rubric_version_id": rubric.json()["id"],
                "model": "synthetic-model-private",
                "prompt_version": "synthetic-v1",
                "language": "en",
                "samples": samples,
            },
        )
        assert created.status_code == 201, created.text
    return Review(app, settings, owner, *people, ws, sibling, UUID(created.json()["id"]), samples)


def _blind(data, review):
    assert data["status"] == "LABELING" and data["report_hash"] is None
    assert data["metrics"] == {} and data["drift"] is None
    assert data.get("review_overlap") is None
    raw = json.dumps(data)
    for actor in (review.owner, review.a, review.b, review.judge):
        assert str(actor) not in raw
    for private in (
        "prediction",
        "split",
        "gold",
        "reviews",
        "labels",
        "resolutions",
        "judge_config",
        "synthetic-model-private",
        "PASS",
        "REJECT",
        "holdout_keys",
    ):
        assert f'"{private}"' not in raw
    if "samples" in data:
        assert data["samples"] == [
            {"key": s["key"], "prompt": s["prompt"], "answer": s["answer"], "reference": None}
            for s in review.samples
        ]


async def _dispute(r):
    for actor, labels in ((r.a, FIRST), (r.b, SECOND)):
        receipt = await r.request(actor, "/reviews", body={"labels": labels}, status=201)
        _blind(receipt, r)
        detail = await r.request(r.b)
        _blind(detail, r)
        assert detail["reviewed"] is (actor == r.b)
        assert detail["review_count"] == (1 if actor == r.a else 2)
        assert "conflicts" not in detail
        if actor == r.a:
            await r.request(r.a, "/reviews", body={"labels": SECOND}, status=409)
            await r.request(r.judge, "/adjudicate", body={"labels": RULING}, status=409)


async def test_independent_votes_and_adjudicator(review):
    r = review
    _blind(await r.request(r.a), r)
    await r.request(r.owner, "/reviews", body={"labels": FIRST}, status=409)
    await r.request(r.a, "/reviews", body={"actor": str(r.b), "labels": FIRST}, status=422)
    await _dispute(r)
    for actor in (r.a, r.b):
        detail = await r.request(actor)
        _blind(detail, r)
        assert "conflicts" not in detail and detail["reviewed"]
        diag = await r.request(actor, "/diagnostics")
        assert diag["metrics"] == {} and diag["drift"] is None
        assert diag.get("review_overlap") is None
    for actor in (r.owner, r.a, r.b):
        await r.request(actor, "/adjudicate", body={"labels": RULING}, status=409)
    independent = await r.request(r.judge)
    _blind(independent, r)
    assert independent["conflicts"] == ["tile-20"]
    await r.request(r.judge, "/adjudicate", body={"labels": SECOND}, status=422)
    done = await r.request(r.judge, "/adjudicate", body={"labels": RULING})
    assert done["status"] == "CALIBRATED" and done["review_count"] == 2
    assert done["metrics"]["reviewer_agreement"] == pytest.approx(2 / 3)


async def test_agreement_does_not_let_reviewers_finalize_their_own_votes(review):
    r = review
    for actor in (r.a, r.b):
        receipt = await r.request(actor, "/reviews", body={"labels": SECOND}, status=201)
        _blind(receipt, r)
    for actor in (r.a, r.b):
        await r.request(actor, "/adjudicate", body={"labels": {}}, status=409)
    assert (await r.request(r.judge))["conflicts"] == []
    done = await r.request(r.judge, "/adjudicate", body={"labels": {}})
    assert done["status"] == "CALIBRATED"
    assert done["metrics"]["reviewer_agreement"] == 1


async def test_workspace_and_actor_isolation(review):
    r = review
    # The owner can manage both workspaces. Membership alone cannot make a run portable.
    assert await r.request(r.owner, "/", workspace=r.sibling) == []
    for actor, workspace, code in (
        (r.viewer, r.workspace, 403),
        (r.org_only, r.workspace, 404),
        (r.owner, r.sibling, 404),
    ):
        for suffix, body in (
            ("", None),
            ("/diagnostics", None),
            ("/reviews", {"labels": FIRST}),
            ("/adjudicate", {"labels": RULING}),
            ("/drift-checks", {"labels": RULING}),
        ):
            await r.request(actor, suffix, workspace=workspace, body=body, status=code)
    assert (await r.request(r.a))["review_count"] == 0
    assert (await r.request(r.owner, "/"))[0]["blind_packet_available"] is True
    assert await r.request(r.viewer, "/") == [
        {
            "id": str(r.run),
            "rubric_version_id": (await r.request(r.owner, "/"))[0]["rubric_version_id"],
            "status": "LABELING",
            "report_hash": None,
        }
    ]


async def _frozen(factory, r):
    async with factory() as session:
        row = await session.get(JudgeCalibrationRun, r.run)
        assert row.workspace_id == r.workspace
        assert row.review_set["reviews"] == {str(r.a): FIRST, str(r.b): SECOND}
        assert row.review_set["adjudicator"] == str(r.judge)
        assert row.review_set["gold"] == SECOND
        assert row.review_set["samples"] == [dict(s, reference=None) for s in r.samples]
        assert "review_overlap" not in row.metrics and "review_overlap" not in row.review_set
        # Independently reproduce the pre-diagnostics, family-less v2 report contract.
        legacy = {
            "workspace": str(r.workspace),
            "run": str(r.run),
            "rubric": str(row.rubric_version_id),
            "judge": row.judge_config,
            "dataset": row.dataset_hash,
            "labels": row.human_labels_version,
            "method": row.method_version,
            "reviews": row.review_set,
            "metrics": row.metrics,
        }
        assert row.dataset_hash == canonical_json_hash(row.review_set["samples"])
        assert row.human_labels_version == canonical_json_hash(SECOND)
        assert row.report_hash == canonical_json_hash(legacy)
        return legacy


async def test_frozen_report_survives_reads_rewrites_and_drift(review, db_factory):
    r = review
    await _dispute(r)
    done = await r.request(r.judge, "/adjudicate", body={"labels": RULING})
    frozen = await _frozen(db_factory, r)
    assert done["report_hash"] == canonical_json_hash(frozen)
    for actor in (r.a, r.judge):
        await r.request(actor, "/reviews", body={"labels": FIRST}, status=409)
        await r.request(actor, "/adjudicate", body={"labels": {"tile-20": "PASS"}}, status=409)
    for actor in (r.a, r.b):
        detail = await r.request(actor)
        assert detail["report_hash"] == done["report_hash"]
        assert {"conflicts", "reviews", "gold", "resolutions", "adjudicator"}.isdisjoint(detail)
        assert all(set(s) == {"key", "prompt", "answer", "reference"} for s in detail["samples"])
        for person in (r.a, r.b, r.judge):
            assert str(person) not in json.dumps(detail)
        diag = await r.request(actor, "/diagnostics")
        for private in ("tile-", str(r.a), str(r.b), str(r.judge), "synthetic-model-private"):
            assert private not in json.dumps(diag)
    assert await _frozen(db_factory, r) == frozen
    changed = await r.request(
        r.owner,
        "/drift-checks",
        body={"labels": {"tile-10": "REJECT", "tile-20": "PASS"}},
        status=201,
    )
    assert changed["status"] == "REJECTED" and changed["drift"]["metrics"]["accuracy"] == 0
    assert changed["report_hash"] == done["report_hash"]
    assert changed.get("review_overlap") == done.get("review_overlap")
    assert await _frozen(db_factory, r) == frozen


_PACKET = "/blind-packet"


async def _packet(r, actor, stage, keys=()):
    import re

    data = await r.request(actor, _PACKET)
    assert set(data) == {"stage", "packet_id", "rubric", "samples"}
    assert data["stage"] == stage
    assert re.fullmatch(r"[0-9a-f]{64}", data["packet_id"])
    assert data["rubric"] == {
        "name": "arithmetic",
        "version": "1",
        "dimensions": {"value": "exact"},
        "reference_required": False,
    }
    # Map by synthetic content, never by position or by a server-supplied source key.
    expected = {s["prompt"]: s for s in r.samples if s["key"] in keys}
    slots = {}
    for item in data["samples"]:
        assert set(item) == {"slot", "prompt", "answer", "reference"}
        source = expected.pop(item["prompt"])
        assert item["answer"] == source["answer"]
        assert item["reference"] == source.get("reference")
        assert re.fullmatch(r"[0-9a-f]{64}", item["slot"])
        slots[source["key"]] = item["slot"]
    assert not expected and len(set(slots.values())) == len(keys)
    return data["packet_id"], slots


def _submission(packet, labels):
    digest, slots = packet
    return {"packet_id": digest, "labels": {slots[k]: v for k, v in labels.items()}}


async def _accept_packet(r, actor, body):
    assert await r.request(actor, _PACKET, body=body, status=201) == {"accepted": True}


async def test_blind_packet_identity_scope_and_exact_coverage(review):
    r = review
    a = await _packet(r, r.a, "REVIEW", FIRST)
    b = await _packet(r, r.b, "REVIEW", FIRST)
    assert a[0] != b[0] and set(a[1].values()).isdisjoint(b[1].values())
    valid = _submission(a, FIRST)
    for actor, workspace, code in (
        (r.viewer, r.workspace, 403),
        (r.org_only, r.workspace, 404),
        (r.owner, r.sibling, 404),
    ):
        for body in (None, valid):
            await r.request(actor, _PACKET, workspace=workspace, body=body, status=code)
    await _packet(r, r.owner, "WAIT")
    await r.request(r.owner, _PACKET, body=valid, status=409)
    for body in (
        valid,
        dict(valid, packet_id=b[0]),
        dict(_submission(b, SECOND), packet_id=a[0]),
        _submission(b, RULING),
    ):
        await r.request(r.b, _PACKET, body=body, status=409)
    assert (await r.request(r.a))["review_count"] == 0
    await _accept_packet(r, r.a, valid)
    await _packet(r, r.a, "WAIT")
    await r.request(r.a, _PACKET, body=valid, status=409)
    assert (await r.request(r.b))["review_count"] == 1


async def test_blind_packet_dispute_and_stale_review_after_stage_change(review, db_factory):
    r = review
    a, b, third = [await _packet(r, actor, "REVIEW", FIRST) for actor in (r.a, r.b, r.judge)]
    await _accept_packet(r, r.a, _submission(a, FIRST))
    # A second open tab is still eligible while the stage and question set are unchanged.
    assert await _packet(r, r.b, "REVIEW", FIRST) == b
    await _accept_packet(r, r.b, _submission(b, SECOND))
    for actor in (r.a, r.b, r.owner):
        await _packet(r, actor, "WAIT")
    ruling = await _packet(r, r.judge, "RESOLVE", RULING)
    assert ruling[0] != third[0] and ruling[1]["tile-20"] != third[1]["tile-20"]
    for body in (
        _submission(third, FIRST),
        dict(_submission(ruling, RULING), packet_id=third[0]),
        dict(_submission(third, RULING), packet_id=ruling[0]),
        _submission(ruling, {}),
    ):
        await r.request(r.judge, _PACKET, body=body, status=409)
    final = _submission(ruling, RULING)
    await r.request(r.owner, _PACKET, body=final, status=409)
    await _accept_packet(r, r.judge, final)
    for actor in (r.owner, r.a, r.b, r.judge):
        await _packet(r, actor, "DONE")
    await r.request(r.judge, _PACKET, body=final, status=409)
    await _frozen(db_factory, r)


async def test_blind_packet_concurrent_agreement_requires_fresh_empty_resolution(review):
    import asyncio

    r = review
    a, b, third = [await _packet(r, actor, "REVIEW", FIRST) for actor in (r.a, r.b, r.judge)]
    await asyncio.gather(
        _accept_packet(r, r.a, _submission(a, SECOND)),
        _accept_packet(r, r.b, _submission(b, SECOND)),
    )
    assert (await r.request(r.judge))["review_count"] == 2
    await r.request(r.judge, _PACKET, body=_submission(third, {}), status=409)
    empty = await _packet(r, r.judge, "RESOLVE")
    assert empty[0] != third[0]
    await _accept_packet(r, r.judge, _submission(empty, {}))
    await _packet(r, r.a, "DONE")
    assert (await r.request(r.owner))["metrics"]["reviewer_agreement"] == 1


async def test_blind_packet_resolves_existing_keyed_ballots(review, db_factory):
    r = review
    await _dispute(r)
    await _packet(r, r.b, "WAIT")
    ruling = await _packet(r, r.judge, "RESOLVE", RULING)
    await _accept_packet(r, r.judge, _submission(ruling, RULING))
    await _frozen(db_factory, r)
    await _packet(r, r.judge, "DONE")


async def test_blind_packet_identical_content_is_bound_to_run(review, db_factory):
    from dataclasses import replace

    r = review
    async with db_factory() as session:
        row = await session.get(JudgeCalibrationRun, r.run)
        payload = {
            k: row.judge_config[k]
            for k in ("profile_id", "scorer_id", "model", "prompt_version", "language")
        }
        payload.update(rubric_version_id=str(row.rubric_version_id), samples=r.samples)
    created = await r.request(r.owner, "/", body=payload, status=201)
    other = replace(r, run=UUID(created["id"]))
    assert other.run != r.run
    first = await _packet(r, r.a, "REVIEW", FIRST)
    second = await _packet(other, r.a, "REVIEW", FIRST)
    assert first[0] != second[0] and set(first[1].values()).isdisjoint(second[1].values())
    old = _submission(first, FIRST)
    for body in (old, dict(old, packet_id=second[0])):
        await other.request(r.a, _PACKET, body=body, status=409)
    await _accept_packet(other, r.a, _submission(second, FIRST))
    assert (await r.request(r.a))["review_count"] == 0
