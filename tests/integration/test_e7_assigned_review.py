"""Assigned expert declarations through real ASGI, control-plane RBAC and migrated PG."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from packages.control_plane.models import User, Workspace, WorkspaceMembership
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration import assigned, prediction
from packages.evaluation.calibration.models import JudgeCalibrationRun
from tests.integration import test_e4_review_isolation as e4

db_factory = e4.db_factory
migrated_database = e4.migrated_database
review = e4.review
pytestmark = e4.pytestmark
OVERLAP = "/diagnostics?include_overlap=true"
RELIABILITY = OVERLAP + "&include_reliability=true"
DIAGNOSTICS = ("/diagnostics", OVERLAP, "/diagnostics?include_reliability=true", RELIABILITY)


def _seat(actor):
    # These are independent synthetic declarations, not verified qualifications.
    return {
        "actor_id": str(actor),
        "person_hash": uuid4().hex + uuid4().hex,
        "qualification_hash": uuid4().hex + uuid4().hex,
    }


def _samples():
    nonce = uuid4().hex
    return [
        {
            "key": f"source-{nonce}-{i}",
            "family_id": f"family-{nonce}-{i}",
            "prompt": f"Batch {nonce}, station {i}: double {n}.",
            "answer": str(2 * n + i % 2),
            "reference": f"Expected product: {2 * n}",
            "prediction": "REJECT" if i % 2 else "PASS",
            "split": "DEV" if i == 3 else "HOLDOUT",
        }
        for i, n in enumerate((13, 17, 23, 29))
    ]


@pytest_asyncio.fixture
async def proposal(review, db_factory):
    async with db_factory() as session:
        row = await session.get(JudgeCalibrationRun, review.run)
        body = {
            k: row.judge_config[k]
            for k in ("profile_id", "scorer_id", "model", "prompt_version", "language")
        }
        body["rubric_version_id"] = str(row.rubric_version_id)
    return dict(
        body,
        samples=_samples(),
        opaque_keys=True,
        assigned_panel={
            "reviewers": [_seat(review.a), _seat(review.b)],
            "adjudicator": _seat(review.judge),
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        },
    )


async def _row(factory, r):
    async with factory() as session:
        return await session.get(JudgeCalibrationRun, r.run)


def _seats(panel):
    return [*panel["reviewers"], panel["adjudicator"]]


def _anonymous(result, r, body, private=()):
    raw = json.dumps(result)
    for field in (
        "samples",
        "holdout_keys",
        "conflicts",
        "assigned_panel",
        "actor",
        "actor_id",
        "person_hash",
        "qualification_hash",
        "packet_id",
        "ballot_receipts",
        "submitted_at",
        "labels_hash",
        "reviews",
        "resolutions",
    ):
        assert f'"{field}"' not in raw
    hidden = [str(r.owner), *private]
    for seat in _seats(body["assigned_panel"]):
        hidden.extend(seat.values())
    for sample in body["samples"]:
        hidden.extend(sample[k] for k in ("key", "family_id", "prompt", "reference"))
    assert all(value not in raw for value in hidden)


async def _create(review, body):
    result = await review.request(review.owner, "/", body=body, status=201)
    _anonymous(result, review, body)
    return replace(review, run=UUID(result["id"]), samples=body["samples"])


async def test_assigned_normalized_population_rejected_before_voting(review, proposal):
    r = review
    before = await r.request(r.owner, "/")
    for variant in ("literal", "whitespace", "nfkc", "casefold"):
        for violation in ("cross_family", "duplicate_prompt", "duplicate_answer"):
            samples = _samples()
            left, right = samples[:2]
            left["answer"] = "Product 26"
            right.update(prompt=left["prompt"], reference=left["reference"])
            if violation != "cross_family":
                # One family: only the repeated normalized pair should invalidate this batch.
                right.update(family_id=left["family_id"], answer=left["answer"])
            # Otherwise the answers differ and only the cross-family prompt is invalid.
            field = "answer" if violation == "duplicate_answer" else "prompt"
            value = right[field]
            right[field] = {
                "literal": value,
                "whitespace": value.replace(" ", " \t  "),
                "nfkc": value.replace("Product", "Ｐroduct").replace("Batch", "Ｂatch"),
                "casefold": value.swapcase(),
            }[variant]
            await r.request(r.owner, "/", body=dict(proposal, samples=samples), status=422)
    assert await r.request(r.owner, "/") == before


@pytest.mark.parametrize("bound", [False, True])
async def test_assigned_multiple_answers_and_recheck_mode(
    review, proposal, db_factory, monkeypatch, bound
):
    mode = "BOUND_WORKER" if bound else "RECREATE_AT_EXPIRY"
    profile = str(uuid4())
    execution = canonical_json_hash({"synthetic_profile": profile})

    async def synthetic_binding(session, workspace_id, actor, config):
        # No credential lookup or model execution. Only the execution digest is consumed.
        assert bound and workspace_id == review.workspace and actor == review.owner
        assert config["model_profile_id"] == profile
        return None, None, execution

    monkeypatch.setattr(prediction, "resolve_prediction", synthetic_binding)
    if bound:
        proposal.update(model_profile_id=profile, prompt_version=prediction.PROMPT_VERSION)
    first, second, third, _ = proposal["samples"]
    second.update(
        prompt=first["prompt"], reference=first["reference"], family_id=first["family_id"]
    )
    if bound:
        second["prompt"] = first["prompt"].replace("Batch ", "Ｂatch   ")
    # A distinct question can reuse the answer, including compatibility characters and spaces.
    first["answer"] = "Product 26"
    third.update(
        prompt=f"Ｂatch  {uuid4().hex}: multiply 26 by 1.",
        answer="Ｐroduct   ２６",
        reference="Expected product: 26",
    )
    r = await _create(review, proposal)
    assert (await r.request(r.owner, "/diagnostics"))["recheck_mode"] == mode
    row = await _row(db_factory, r)
    assert row.judge_config.get("execution_hash") == (execution if bound else None)
    assert row.judge_config.get("model_profile_id") == (profile if bound else None)
    # The E4 helper indexes by prompt alone. Here both answers must survive independently.
    expected = {(s["prompt"], s["answer"]): s for s in r.samples}
    for actor in (r.a, r.b):
        packet = await r.request(actor, e4._PACKET)
        assert packet["stage"] == "REVIEW"
        remaining = expected.copy()
        labels = {}
        for item in packet["samples"]:
            assert set(item) == {"slot", "prompt", "answer", "reference"}
            source = remaining.pop((item["prompt"], item["answer"]))
            assert item["reference"] == source["reference"]
            labels[item["slot"]] = source["prediction"]
        assert not remaining and len(labels) == len(r.samples)
        await e4._accept_packet(r, actor, {"packet_id": packet["packet_id"], "labels": labels})
    empty = await e4._packet(r, r.judge, "RESOLVE")
    await e4._accept_packet(r, r.judge, e4._submission(empty, {}))
    assert (await r.request(r.owner))["status"] == "CALIBRATED"
    await r.request(r.owner, "/drift-checks", body={"labels": {}}, status=409)
    for url in DIAGNOSTICS:
        diag = await r.request(r.owner, url)
        _anonymous(diag, r, proposal, (profile, execution))
        assert diag["recheck_mode"] == mode
        if url == RELIABILITY:
            stats = diag["panel_reliability"]
            assert stats["source"] == "DECLARED_PANEL"
            assert (stats["items"], stats["families"], stats["votes"]) == (3, 2, 6)
        else:
            assert "panel_reliability" not in diag


async def test_ineligible_seats_are_indistinguishable(review, proposal, db_factory):
    r = review
    async with db_factory() as session:
        org = (await session.get(Workspace, r.workspace)).organization_id
        session.add(
            WorkspaceMembership(
                organization_id=org, workspace_id=r.sibling, user_id=r.org_only, role="DEVELOPER"
            )
        )
        await session.commit()
    # This valid manager of a sibling workspace cannot join this workspace's panel.
    assert await r.request(r.org_only, "/", workspace=r.sibling) == []
    before = await r.request(r.owner, "/")
    errors = set()
    for actor in (uuid4(), r.viewer, r.org_only, r.owner, r.judge):
        if actor == r.judge:
            async with db_factory() as session:
                (await session.get(User, actor)).is_active = False
                await session.commit()
        for pos in range(3):
            body = deepcopy(proposal)
            seats = _seats(body["assigned_panel"])
            if actor == r.judge:
                # Keep all three account IDs distinct while moving the inactive seat.
                seats[pos]["actor_id"], seats[2]["actor_id"] = (
                    seats[2]["actor_id"],
                    seats[pos]["actor_id"],
                )
            else:
                seats[pos]["actor_id"] = str(actor)
            result = await r.request(r.owner, "/", body=body, status=422)
            err = result["error"]
            assert str(actor) not in json.dumps(result)
            errors.add((err["code"], err["message"]))
    assert len(errors) == 1
    assert await r.request(r.owner, "/") == before


async def test_panel_identity_shape_and_dataset_requirements(review, proposal):
    r = review
    for field in ("actor_id", "person_hash", "qualification_hash"):
        for pos in (1, 2):
            body = deepcopy(proposal)
            seats = _seats(body["assigned_panel"])
            seats[pos][field] = seats[0][field]
            await r.request(r.owner, "/", body=body, status=422)
    for field in ("person_hash", "qualification_hash"):
        for bad in ("A" * 64, "0" * 63, "g" * 64, "0" * 65):
            body = deepcopy(proposal)
            body["assigned_panel"]["adjudicator"][field] = bad
            await r.request(r.owner, "/", body=body, status=422)
    for change in (
        lambda b: b.pop("opaque_keys"),
        lambda b: b.update(opaque_keys=False),
        lambda b: b["samples"][0].pop("reference"),
        lambda b: b["samples"][1].pop("family_id"),
        lambda b: b["assigned_panel"].pop("adjudicator"),
        lambda b: b["assigned_panel"]["reviewers"].pop(),
        lambda b: b["assigned_panel"]["reviewers"].append(_seat(uuid4())),
        lambda b: b["assigned_panel"].pop("expires_at"),
        lambda b: b["assigned_panel"].update(expires_at=4070908800),
        lambda b: b["assigned_panel"].update(expires_at="2099-01-01T00:00:00"),
        lambda b: b["assigned_panel"].update(expires_at="2001-01-01T00:00:00Z"),
    ):
        body = deepcopy(proposal)
        change(body)
        await r.request(r.owner, "/", body=body, status=422)
    assert len(await r.request(r.owner, "/")) == 1


async def _cast(r, factory, actor, ballot):
    start = datetime.now(UTC) - timedelta(seconds=1)
    await e4._accept_packet(r, actor, ballot)
    end = datetime.now(UTC) + timedelta(seconds=1)
    saved = (await _row(factory, r)).review_set
    receipt = saved["ballot_receipts"][str(actor)]
    resolver = actor == r.judge
    labels = saved["resolutions"] if resolver else saved["reviews"][str(actor)]
    assert receipt["stage"] == ("RESOLVE" if resolver else "REVIEW")
    assert receipt["packet_id"] == ballot["packet_id"]
    assert receipt["labels_hash"] == canonical_json_hash(labels)
    stamp = datetime.fromisoformat(receipt["submitted_at"])
    assert stamp.tzinfo and start <= stamp <= end
    assert (
        datetime.fromisoformat(saved["assigned_at"])
        <= stamp
        < datetime.fromisoformat(saved["assigned_panel"]["expires_at"])
    )
    await r.request(actor, e4._PACKET, body=ballot, status=409)
    assert (await _row(factory, r)).review_set == saved
    return receipt


@pytest.mark.parametrize("dispute", [False, True])
async def test_designated_ballots_and_frozen_anonymous_report(
    review, proposal, db_factory, dispute
):
    r = await _create(review, proposal)
    async with db_factory() as session:
        # Promote a fourth, unassigned manager without changing the three nominees.
        (await session.get(WorkspaceMembership, (r.workspace, r.viewer))).role = "DEVELOPER"
        await session.commit()
    outsider = r.viewer
    row = await _row(db_factory, r)
    panel = row.review_set["assigned_panel"]
    assert _seats(panel) == _seats(proposal["assigned_panel"])
    assert datetime.fromisoformat(panel["expires_at"]) == datetime.fromisoformat(
        proposal["assigned_panel"]["expires_at"]
    )
    assert "assigned_panel" not in row.judge_config
    _anonymous(row.judge_config, r, proposal)
    by_prompt = {s["prompt"]: s["key"] for s in row.review_set["samples"]}
    gold = {s["key"]: s["prediction"] for s in r.samples}
    assert set(by_prompt.values()).isdisjoint(gold)
    stored = {s["key"]: s["prediction"] for s in row.review_set["samples"]}
    disputed = r.samples[1]
    first = {**gold, disputed["key"]: "PASS"} if dispute else gold
    ruling = {disputed["key"]: "REJECT"} if dispute else {}
    keyed = {by_prompt[disputed["prompt"]]: "REJECT"} if dispute else {}
    a, b = [await e4._packet(r, actor, "REVIEW", gold) for actor in (r.a, r.b)]
    assert a[0] != b[0] and set(a[1].values()).isdisjoint(b[1].values())
    ballot = e4._submission(a, first)
    for actor in (r.owner, outsider, r.judge):
        await e4._packet(r, actor, "WAIT")
        await r.request(actor, e4._PACKET, body=ballot, status=409)
        _anonymous(await r.request(actor), r, proposal)
    for labels in (gold, stored):
        await r.request(r.a, "/reviews", body={"labels": labels}, status=409)
    await r.request(r.b, e4._PACKET, body=ballot, status=409)
    await r.request(
        r.a, e4._PACKET, body=dict(ballot, submitted_at=panel["expires_at"]), status=422
    )
    assert (await r.request(r.owner))["review_count"] == 0
    receipts = {str(r.a): await _cast(r, db_factory, r.a, ballot)}
    await e4._packet(r, r.a, "WAIT")
    await e4._packet(r, r.judge, "WAIT")
    assert await e4._packet(r, r.b, "REVIEW", gold) == b
    receipts[str(r.b)] = await _cast(r, db_factory, r.b, e4._submission(b, gold))
    detail = await r.request(r.judge)
    assert detail["status"] == "LABELING" and detail["review_count"] == 2
    assert detail["report_hash"] is None and not detail["metrics"]
    _anonymous(detail, r, proposal)
    pending = await r.request(r.judge, RELIABILITY)
    assert "panel_reliability" not in pending
    assert pending == await r.request(r.judge, OVERLAP)
    for actor in (r.owner, outsider, r.judge):
        await r.request(actor, "/adjudicate", body={"labels": keyed}, status=409)
    resolution = await e4._packet(r, r.judge, "RESOLVE", ruling)
    final = e4._submission(resolution, ruling)
    for actor in (r.owner, outsider, r.a, r.b):
        await e4._packet(r, actor, "WAIT")
        await r.request(actor, e4._PACKET, body=final, status=409)
    receipts[str(r.judge)] = await _cast(r, db_factory, r.judge, final)
    row = await _row(db_factory, r)
    assert row.status == "CALIBRATED"
    assert row.review_set["assigned_panel"] == panel
    assert row.review_set["adjudicator"] == str(r.judge)
    assert row.review_set["gold"] == stored
    assert row.human_labels_version == canonical_json_hash(stored)
    assert row.review_set["ballot_receipts"] == receipts
    assert row.review_set["reviews"] == {
        str(r.a): {by_prompt[s["prompt"]]: first[s["key"]] for s in r.samples},
        str(r.b): stored,
    }
    assert row.review_set["resolutions"] == keyed
    expected = canonical_json_hash(
        {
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
    )
    assert row.report_hash == expected
    assert assigned.validate_assignment(row)
    assert row.metrics["reviewer_agreement"] == pytest.approx(3 / 4 if dispute else 1)
    private = [*stored, a[0], b[0], resolution[0], str(outsider)]
    _anonymous(row.metrics, r, proposal, private)
    assert "panel_reliability" not in row.metrics
    legacy = await r.request(r.owner, OVERLAP)
    assert "panel_reliability" not in legacy
    single_flag = await r.request(r.owner, "/diagnostics?include_reliability=true")
    assert "panel_reliability" not in single_flag
    extended = await r.request(r.owner, RELIABILITY)
    _anonymous(extended, r, proposal, private)
    reliability = extended.pop("panel_reliability")
    assert extended == legacy
    # Only two independent votes per HOLDOUT item. Neither DEV nor arbitration counts.
    assert reliability["source"] == "DECLARED_PANEL"
    assert (reliability["items"], reliability["families"], reliability["votes"]) == (3, 3, 6)
    assert reliability["coverage"] == 1
    assert reliability["krippendorff_alpha"] == pytest.approx(0 if dispute else 1)
    assert reliability["human_pairwise_agreement"] == pytest.approx(2 / 3 if dispute else 1)
    assert reliability["model_vs_single_agreement"] == pytest.approx(5 / 6 if dispute else 1)
    assert reliability["model_minus_human"] == pytest.approx(1 / 6 if dispute else 0)
    low, high = reliability["delta_ci95"]
    assert 0 <= low <= reliability["model_minus_human"] <= high <= (0.5 if dispute else 0)
    holdout = {
        s["key"]: s["prediction"] for s in row.review_set["samples"] if s["split"] == "HOLDOUT"
    }
    # Even exact internal keys cannot turn a recreate-only panel into a manual check.
    for labels in ({}, gold, ballot["labels"], holdout, dict.fromkeys(holdout, "REJECT")):
        await r.request(r.owner, "/drift-checks", body={"labels": labels}, status=409)
    unchanged = await _row(db_factory, r)
    assert unchanged.drift_checks == row.drift_checks == []
    assert unchanged.report_hash == expected and unchanged.status == "CALIBRATED"
    assert unchanged.next_check_at == row.next_check_at
    for actor in (r.owner, outsider, r.a, r.b, r.judge):
        await e4._packet(r, actor, "WAIT")
        detail = await r.request(actor)
        assert detail["report_hash"] == expected
        _anonymous(detail, r, proposal, private)
        _anonymous(await r.request(actor, OVERLAP), r, proposal, private)
        _anonymous(await r.request(actor, "/"), r, proposal, private)
    assert (await _row(db_factory, r)).review_set == row.review_set


async def test_assignment_is_workspace_local_and_permission_is_live(review, proposal, db_factory):
    r = await _create(review, proposal)
    labels = {s["key"]: s["prediction"] for s in r.samples}
    ballot = e4._submission(await e4._packet(r, r.a, "REVIEW", labels), labels)
    for actor, workspace, code in (
        (r.viewer, r.workspace, 403),
        (r.org_only, r.workspace, 404),
        (r.owner, r.sibling, 404),
    ):
        for body in (None, ballot):
            await r.request(actor, e4._PACKET, body=body, workspace=workspace, status=code)
    other = await _create(review, dict(proposal, samples=_samples()))
    await other.request(r.a, e4._PACKET, body=ballot, status=409)
    async with db_factory() as session:
        (await session.get(WorkspaceMembership, (r.workspace, r.a))).role = "VIEWER"
        await session.commit()
    for body in (None, ballot):
        await r.request(r.a, e4._PACKET, body=body, status=403)
    for run in (r, other):
        assert (await run.request(r.owner))["review_count"] == 0


@pytest.mark.parametrize("at_resolution", [False, True])
async def test_expiry_blocks_previously_issued_packets(
    review, proposal, db_factory, at_resolution, monkeypatch
):
    r = await _create(review, proposal)
    labels = {s["key"]: s["prediction"] for s in r.samples}
    if at_resolution:
        for actor in (r.a, r.b):
            packet = await e4._packet(r, actor, "REVIEW", labels)
            await e4._accept_packet(r, actor, e4._submission(packet, labels))
        labels = {}
    actor = r.judge if at_resolution else r.a
    packet = await e4._packet(r, actor, "RESOLVE" if at_resolution else "REVIEW", labels)
    # Keep the signed inputs fixed: changing expires_at would invalidate the packet anyway.
    saved = (await _row(db_factory, r)).review_set
    deadline = datetime.fromisoformat(saved["assigned_panel"]["expires_at"])
    monkeypatch.setattr(assigned, "_now", lambda: deadline)
    await e4._packet(r, actor, "WAIT")
    await r.request(actor, e4._PACKET, body=e4._submission(packet, labels), status=409)
    assert (await _row(db_factory, r)).review_set == saved


async def test_ordinary_keyed_review_remains_available(review, proposal):
    await _create(review, proposal)
    await e4._dispute(review)
    assert (await review.request(review.judge))["conflicts"] == list(e4.RULING)
    done = await review.request(review.judge, "/adjudicate", body={"labels": e4.RULING})
    assert done["status"] == "CALIBRATED"
    for url in DIAGNOSTICS:
        diag = await review.request(review.owner, url)
        assert "recheck_mode" not in diag and "panel_reliability" not in diag
    await e4._packet(review, review.a, "DONE")
    ordinary = {s["key"]: s["prediction"] for s in review.samples if s["split"] == "HOLDOUT"}
    drift = await review.request(
        review.owner, "/drift-checks", body={"labels": ordinary}, status=201
    )
    assert drift["report_hash"] == done["report_hash"]
