"""In-memory ReviewService reports only. No stored review or evaluation data."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.ballots import Ballot, packet, submit
from packages.evaluation.calibration.panel_report import panel_diagnostics
from packages.evaluation.calibration.reviews import CalibrationSet, ReviewService, report_hash

P, R = "PASS", "REJECT"
pytestmark = pytest.mark.asyncio


async def _report(*, declared=False, resolution=P, constant=False):
    rubric = SimpleNamespace(
        id=uuid4(), reference_required=False, name="demo", version="1", dimensions={}, anchors={}
    )
    session = Mock(
        flush=AsyncMock(), scalar=AsyncMock(side_effect=[rubric, SimpleNamespace(domain="demo")])
    )
    service = ReviewService(session, uuid4())
    seats = [
        dict(actor_id=uuid4(), person_hash=f"{i:064x}", qualification_hash=f"{10 + i:064x}")
        for i in range(1, 4)
    ]
    panel = dict(
        reviewers=seats[:2],
        adjudicator=seats[2],
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    samples = [
        dict(
            key=key,
            prompt=key,
            answer="synthetic",
            reference="demo",
            family_id="single" if constant and key != "dev" else family,
            prediction=P if constant else prediction,
            split="DEV" if key == "dev" else "HOLDOUT",
        )
        for key, family, prediction in (
            ("a", "left", P),
            ("b", "left", P),
            ("c", "right", R),
            ("dev", "development", P),
        )
    ]
    payload = CalibrationSet(
        profile_id=uuid4(),
        scorer_id="demo",
        rubric_version_id=rubric.id,
        model="demo",
        prompt_version="1",
        language="en",
        opaque_keys=declared,
        assigned_panel=panel if declared else None,
        samples=samples,
    )
    run = await service.create(uuid4(), payload)
    run.id = uuid4()
    session.scalar = AsyncMock(return_value=run)
    first = dict(a=P, b=P, c=P if constant else R, dev=R)
    second = {**first, "b": P if constant else R}
    for seat, labels in zip(seats, [first, second, {"b": resolution}], strict=True):
        actor = seat["actor_id"]
        ballot = packet(run, actor)
        votes = {row["slot"]: labels[row["prompt"]] for row in ballot["samples"]}
        await submit(service, run.id, actor, Ballot(packet_id=ballot["packet_id"], labels=votes))
    return run


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("resolution,status", [(P, "CALIBRATED"), (R, "REJECTED")])
async def test_blind_only_with_real_ballot_flow(declared, resolution, status):
    run = await _report(declared=declared, resolution=resolution)
    assert run.status == status
    before = deepcopy(run.review_set)
    # JSON object order is immaterial, including for opaque ballot keys.
    run.review_set["families"] = dict(reversed(run.review_set["families"].items()))
    result = panel_diagnostics(run)
    assert result == {
        "source": "DECLARED_PANEL" if declared else "ACCOUNT_ONLY",
        "items": 3,
        "families": 2,
        "votes": 6,
        "coverage": 1.0,
        "krippendorff_alpha": pytest.approx(4 / 9),
        "human_pairwise_agreement": pytest.approx(2 / 3),
        "model_vs_single_agreement": pytest.approx(5 / 6),
        "model_minus_human": pytest.approx(1 / 6),
        "delta_ci95": [0.0, 0.25],
    }
    assert run.review_set == before and report_hash(run) == run.report_hash
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    run.status = "REJECTED"
    run.drift_checks = [{"prediction_hash": "0" * 64}]
    assert panel_diagnostics(run) == result


async def test_single_family_and_undefined_alpha():
    result = panel_diagnostics(await _report(constant=True))
    assert result["families"] == 1
    assert result["krippendorff_alpha"] is result["delta_ci95"] is None
    assert result["human_pairwise_agreement"] == result["model_vs_single_agreement"] == 1.0


@pytest.mark.parametrize("field", ["assigned_panel", "ballot_receipts", "assigned_at"])
async def test_no_partial_declaration_or_fallback_to_accounts(field):
    legacy = await _report()
    declared = await _report(declared=True)
    # Even a genuine field from a different report cannot upgrade the source.
    legacy.review_set[field] = declared.review_set.pop(field)
    for run in (legacy, declared):
        run.report_hash = report_hash(run)
        assert panel_diagnostics(run) is None
    legacy.review_set[field] = None
    legacy.report_hash = report_hash(legacy)
    assert panel_diagnostics(legacy) is None


@pytest.mark.parametrize("change", ["reviewer", "packet", "labels", "resolver"])
async def test_resealed_assignment_evidence_must_verify(change):
    run = await _report(declared=True)
    data = run.review_set
    receipts = data["ballot_receipts"]
    reviewer = next(iter(data["reviews"]))
    if change == "reviewer":
        data["assigned_panel"]["reviewers"][0]["actor_id"] = str(uuid4())
    elif change == "resolver":
        receipts.pop(data["adjudicator"])
    elif change == "packet":
        receipts[reviewer]["packet_id"] = "0" * 64
    else:
        receipts[reviewer]["labels_hash"] = "0" * 64
    run.report_hash = report_hash(run)
    assert panel_diagnostics(run) is None


@pytest.mark.parametrize("role", ["creator", "adjudicator", "alias"])
async def test_independent_account_slots(role):
    run = await _report()
    data = run.review_set
    first, second = data["reviews"]
    if role == "alias":
        data["reviews"][first.replace("-", "")] = data["reviews"].pop(second)
    else:
        data[role] = first
    run.report_hash = report_hash(run)
    assert panel_diagnostics(run) is None


async def test_only_frozen_and_fully_verifiable():
    run = await _report()
    for state in ("LABELING", "PENDING", None):
        run.status = state
        assert panel_diagnostics(run) is None
    run.status = "CALIBRATED"
    original = run.report_hash
    for digest in (None, "", "0" * 64):
        run.report_hash = digest
        assert panel_diagnostics(run) is None
    run.report_hash = original
    run.metrics["count"] += 1
    assert panel_diagnostics(run) is None
    run.metrics["count"] = float("nan")
    assert panel_diagnostics(run) is None
    assert panel_diagnostics(SimpleNamespace(status="REJECTED")) is None


@pytest.mark.parametrize(
    "problem",
    ["one", "three", "dispute", "dev", "extra", "invalid", "empty", "shape"],
)
async def test_complete_initial_ballots_required_even_with_gold(problem):
    run = await _report()
    reviews = run.review_set["reviews"]
    actor = next(iter(reviews))
    labels = reviews[actor]
    assert run.review_set["gold"]["b"] == run.review_set["resolutions"]["b"] == P
    if problem == "one":
        reviews.pop(actor)
    elif problem == "three":
        reviews[str(uuid4())] = labels.copy()
    elif problem == "dispute":
        labels.pop("b")
    elif problem == "dev":
        labels.pop("dev")
    elif problem == "extra":
        labels["unplanned"] = P
    elif problem == "shape":
        reviews[actor] = list(labels)
    else:
        labels["a"] = None if problem == "empty" else "ABSTAIN"
    run.report_hash = report_hash(run)
    assert panel_diagnostics(run) is None


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "extra",
        "remapped",
        "inline",
        "cross_family",
        "cross_prompt",
        "duplicate_key",
        "duplicate_pair",
        "split_prompt",
        "bad_split",
        "bad_model",
        "padded_key",
        "empty_family",
        "no_holdout",
    ],
)
async def test_resealed_population_conflicts(problem):
    run = await _report()
    rows, families = run.review_set["samples"], run.review_set["families"]
    if problem == "missing":
        families.pop("dev")
    elif problem == "extra":
        families["unplanned"] = "other"
    elif problem == "remapped":
        families["a"] = "unbound"
    elif problem == "inline":
        rows[0]["family_id"] = "other"
    elif problem == "cross_family":
        families["dev"] = families["a"]
    elif problem == "cross_prompt":
        rows[-1].update(prompt="Ａ", answer="other")
    elif problem == "duplicate_key":
        rows.append(rows[0].copy())
    elif problem == "duplicate_pair":
        rows[1].update(prompt="Ａ", answer="SYNTHETIC")
    elif problem == "split_prompt":
        rows[2].update(prompt="a", answer="other")
    elif problem == "bad_split":
        rows[0]["split"] = "TEST"
    elif problem == "bad_model":
        rows[0]["prediction"] = "ABSTAIN"
    elif problem == "padded_key":
        rows[0]["key"] = " a "
        families[" a "] = families.pop("a")
    elif problem == "empty_family":
        families["c"] = " "
    else:
        for row in rows:
            row["split"] = "DEV"
    if problem not in ("missing", "remapped"):
        run.dataset_hash = canonical_json_hash(
            [{**row, "family_id": families[row["key"]]} for row in rows]
        )
    run.report_hash = report_hash(run)
    assert panel_diagnostics(run) is None
