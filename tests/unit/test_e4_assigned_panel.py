"""Synthetic appointments only. No database, external identity service or real dataset."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration import assigned
from packages.evaluation.calibration.ballots import Ballot, packet, submit
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Labels,
    ReviewService,
    RubricVersion,
    Run,
    report_hash,
)
from packages.evaluation.scoring.models import EvaluationProfile
from tests.unit.test_eval05_calibration import session as memory_session

session = memory_session
OWNER, A, B, C, OTHER = (UUID(int=i) for i in range(1, 6))
START = datetime(2035, 1, 1, tzinfo=UTC)
END = START + timedelta(hours=1)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(assigned, "_now", lambda: START)


class Memory:
    def __init__(self):
        self.rubric = RubricVersion(
            id=uuid4(),
            name="demo",
            version="1",
            dimensions={"correct": "exact"},
            anchors={},
            reference_required=False,
        )
        self.profile = EvaluationProfile(id=uuid4(), domain="demo")
        self.run = None

    async def scalar(self, query):
        entity = query.column_descriptions[0]["entity"]
        return {RubricVersion: self.rubric, EvaluationProfile: self.profile, Run: self.run}[entity]

    def add(self, row):
        self.run = row
        row.id, row.metrics = uuid4(), {}

    async def flush(self):
        pass


def seat(actor):
    return dict(
        actor_id=actor,
        person_hash=f"{actor.int:064x}",
        qualification_hash=f"{100 + actor.int:064x}",
    )


def batch():
    db = Memory()
    return ReviewService(db, uuid4()), dict(
        profile_id=db.profile.id,
        rubric_version_id=db.rubric.id,
        scorer_id="demo",
        model="demo",
        prompt_version="1",
        language="en",
        opaque_keys=True,
        assigned_panel=dict(
            reviewers=[seat(A), seat(B)], adjudicator=seat(C), expires_at=END.isoformat()
        ),
        samples=[
            dict(
                key=f"key{i}",
                family_id=f"family{i}",
                split="HOLDOUT",
                prompt=str(i),
                answer="1",
                reference=str(i),
                prediction=v,
            )
            for i, v in enumerate(("REJECT", "PASS"))
        ],
    )


def vote(p, *, dispute=False):
    return Ballot(
        packet_id=p["packet_id"],
        labels={
            row["slot"]: "PASS" if dispute or row["prompt"] == "1" else "REJECT"
            for row in p["samples"]
        },
    )


async def rejected(action, status=409):
    with pytest.raises(AgentHubError) as exc:
        await action
    assert exc.value.status_code == status


@pytest.mark.parametrize("field", ["actor_id", "person_hash", "qualification_hash"])
def test_distinct_seats(field):
    _, data = batch()
    panel = data["assigned_panel"]
    panel["adjudicator"][field] = panel["reviewers"][0][field]
    with pytest.raises(ValidationError):
        CalibrationSet(**data)


@pytest.mark.parametrize(
    "bad", ["size", "extra", "uppercase", "short", "naive", "epoch", "numeric"]
)
def test_strict_declaration(bad):
    _, data = batch()
    panel = data["assigned_panel"]
    if bad == "size":
        panel["reviewers"].pop()
    elif bad == "extra":
        panel["adjudicator"]["verified"] = True
    elif bad in {"uppercase", "short"}:
        panel["adjudicator"]["qualification_hash"] = "A" * 64 if bad == "uppercase" else "a" * 63
    else:
        panel["expires_at"] = {
            "naive": "2035-01-02T00:00:00",
            "epoch": 2200000000,
            "numeric": "2200000000",
        }[bad]
    with pytest.raises(ValidationError):
        CalibrationSet(**data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["owner_review", "owner_resolve", "expired", "opaque", "family", "ref"]
)
async def test_invalid_creation(bad):
    service, data = batch()
    panel = data["assigned_panel"]
    if bad == "owner_review":
        panel["reviewers"][1] = seat(OWNER)
    elif bad == "owner_resolve":
        panel["adjudicator"] = seat(OWNER)
    elif bad == "expired":
        panel["expires_at"] = START
    elif bad == "opaque":
        data["opaque_keys"] = False
    else:
        data["samples"][0].pop("reference" if bad == "ref" else "family_id")
    await rejected(service.create(OWNER, CalibrationSet(**data)), 422)
    assert service.session.run is None


@pytest.mark.asyncio
@pytest.mark.parametrize("dispute", [True, False])
async def test_assigned_flow(dispute, monkeypatch):
    service, data = batch()
    run = await service.create(OWNER, CalibrationSet(**data))
    assert "assigned_panel" not in run.judge_config and not assigned.validate_assignment(run)
    pa, pb = packet(run, A), packet(run, B)
    assert set(pa) == {"stage", "samples", "rubric", "packet_id"}
    assert pa["stage"] == pb["stage"] == "REVIEW"
    assert pa["packet_id"] != pb["packet_id"]
    for actor in (C, OWNER, OTHER):
        p = packet(run, actor)
        assert p["stage"] == "WAIT" and not p["samples"]
        await rejected(submit(service, run.id, actor, vote(p)))
    await rejected(submit(service, run.id, B, vote(pa)))
    raw = Labels(labels={s["key"]: s["prediction"] for s in run.review_set["samples"]})
    await rejected(service.review(run.id, A, raw))
    await submit(service, run.id, A, vote(pa))
    await rejected(submit(service, run.id, A, vote(pa)))
    assert packet(run, B) == pb
    await submit(service, run.id, B, vote(pb, dispute=dispute))
    for actor in (A, B, OWNER, OTHER):
        assert packet(run, actor)["stage"] == "WAIT"
    pc = packet(run, C)
    assert pc["stage"] == "RESOLVE" and len(pc["samples"]) == int(dispute)
    resolution = Labels(
        labels={
            s["key"]: s["prediction"]
            for s in run.review_set["samples"]
            if dispute and s["prompt"] == "0"
        }
    )
    await rejected(service.adjudicate(run.id, C, resolution))
    await rejected(submit(service, run.id, OWNER, vote(pc)))
    await submit(service, run.id, C, vote(pc))
    await rejected(submit(service, run.id, C, vote(pc)))
    assert run.status == "CALIBRATED" and report_hash(run) == run.report_hash
    assert assigned.validate_assignment(run)
    monkeypatch.setattr(assigned, "_now", lambda: END)
    assert assigned.validate_assignment(run)
    for actor, p in ((A, pa), (B, pb), (C, pc)):
        evidence = run.review_set["ballot_receipts"][str(actor)]
        assert evidence["packet_id"] == p["packet_id"]
        assert datetime.fromisoformat(evidence["submitted_at"]) == START
    original = deepcopy(run.review_set)
    for key, value in (
        ("submitted_at", END.isoformat()),
        ("packet_id", "0" * 64),
        ("stage", "REVIEW"),
        ("labels_hash", "0" * 64),
    ):
        run.review_set = deepcopy(original)
        run.review_set["ballot_receipts"][str(C)][key] = value
        run.report_hash = report_hash(run)
        assert not assigned.validate_assignment(run)
    run.review_set = original
    run.review_set["assigned_panel"]["adjudicator"]["qualification_hash"] = "f" * 64
    run.report_hash = report_hash(run)
    assert not assigned.validate_assignment(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [B, C])
async def test_expired_while_open(actor, monkeypatch):
    service, data = batch()
    run = await service.create(OWNER, CalibrationSet(**data))
    await submit(service, run.id, A, vote(packet(run, A)))
    if actor == C:
        await submit(service, run.id, B, vote(packet(run, B)))
    payload = vote(packet(run, actor))
    before = deepcopy(run.review_set)
    monkeypatch.setattr(assigned, "_now", lambda: END)
    assert packet(run, actor)["stage"] == "WAIT" and not packet(run, actor)["samples"]
    await rejected(submit(service, run.id, actor, payload))
    assert before == run.review_set


@pytest.mark.asyncio
async def test_expiry_between_projection_and_acceptance(monkeypatch):
    service, data = batch()
    run = await service.create(OWNER, CalibrationSet(**data))
    payload = vote(packet(run, A))
    ticks = iter([START, END])
    monkeypatch.setattr(assigned, "_now", lambda: next(ticks))
    await rejected(submit(service, run.id, A, payload))
    assert not run.review_set["reviews"] and not run.review_set["ballot_receipts"]


@pytest.mark.asyncio
async def test_stale_declaration_and_partial_ballot():
    service, data = batch()
    run = await service.create(OWNER, CalibrationSet(**data))
    payload = vote(packet(run, A))
    run.review_set["assigned_panel"]["reviewers"][1]["person_hash"] = "a" * 64
    await rejected(submit(service, run.id, A, payload))
    fresh = vote(packet(run, A))
    fresh.labels.popitem()
    await rejected(submit(service, run.id, A, fresh))
    assert not run.review_set["reviews"] and not run.review_set["ballot_receipts"]


@pytest.mark.asyncio
async def test_database_round_trip(session):
    seed, data = batch()
    for row in (seed.session.rubric, seed.session.profile):
        row.workspace_id = seed.workspace
        row.created_by = OWNER
        session.add(row)
    await session.commit()
    service = ReviewService(session, seed.workspace)
    data["assigned_panel"]["expires_at"] = "2035-01-01T09:00:00+08:00"
    run = await service.create(OWNER, CalibrationSet(**data))
    await session.commit()
    for actor in (B, A, C):
        current = await service.get(run.id)
        await submit(service, run.id, actor, vote(packet(current, actor), dispute=actor == B))
        await session.commit()
    frozen = await service.get(run.id)
    assert frozen is not run and assigned.validate_assignment(frozen)
    assert frozen.review_set["ballot_receipts"][str(C)]["stage"] == "RESOLVE"
    assert frozen.report_hash == report_hash(frozen)


@pytest.mark.asyncio
async def test_legacy_mixed_inputs():
    service, data = batch()
    data.pop("assigned_panel")
    data["opaque_keys"] = False
    run = await service.create(OWNER, CalibrationSet(**data))
    await service.review(run.id, A, Labels(labels={"key0": "REJECT", "key1": "PASS"}))
    await submit(service, run.id, B, vote(packet(run, B)))
    assert packet(run, OWNER)["stage"] == "RESOLVE"
    await service.adjudicate(run.id, OWNER, Labels(labels={}))
    assert packet(run, A)["stage"] == "DONE"
    assert "ballot_receipts" not in run.review_set
    assert not assigned.validate_assignment(run)
