"""Synthetic blind calibration with a mocked session and real ReviewService."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Labels,
    ReviewService,
    Sample,
    report_hash,
    summary,
)

DIAG = "family_error_pass_diagnostics"


def rows():
    return [
        dict(
            key=k,
            prompt=f"case {k}",
            answer=k,
            prediction="PASS" if k in "dp" else "REJECT",
            split="DEV" if k == "d" else "HOLDOUT",
            family_id=f,
        )
        for k, f in zip("abcdp", ["Ｆoo", " foo ", "bar", "development", "positive"], strict=True)
    ]


async def create(samples):
    rubric = SimpleNamespace(
        id=uuid4(), reference_required=False, name="test", version="1", dimensions={}, anchors={}
    )
    session = Mock(
        flush=AsyncMock(), scalar=AsyncMock(side_effect=[rubric, SimpleNamespace(domain="test")])
    )
    service = ReviewService(session, uuid4())
    payload = CalibrationSet(
        profile_id=uuid4(),
        scorer_id="judge",
        rubric_version_id=rubric.id,
        model="mock",
        prompt_version="1",
        language="en",
        samples=samples,
    )
    run = await service.create(uuid4(), payload)
    run.id = uuid4()
    session.scalar = AsyncMock(return_value=run)
    return service, run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"family_id": None},
        {"family_id": " ＦＯＯ "},
        {"prompt": " ＣASE\t A "},
    ],
)
async def test_split_guards(change):
    samples = rows()
    samples[3].update(change)
    with pytest.raises(AgentHubError):
        await create(samples)


def test_empty_family_and_duplicate_review_keys():
    with pytest.raises(ValidationError):
        Sample.model_validate({**rows()[0], "family_id": "　\t"})
    with pytest.raises(ValidationError):
        Labels(labels={"a": "PASS", " a ": "REJECT"})


@pytest.mark.asyncio
async def test_family_calibration_and_drift():
    service, run = await create(rows())
    assert "family_id" not in str(run.review_set["samples"])
    gold = {s["key"]: s["prediction"] for s in rows()}
    gold["d"] = "REJECT"  # DEV false accept must never enter either risk estimate.
    await service.review(run.id, uuid4(), Labels(labels={**gold, "a": "PASS"}))
    await service.review(run.id, uuid4(), Labels(labels=gold))
    await service.adjudicate(run.id, uuid4(), Labels(labels={"a": "REJECT"}))
    assert run.status == "CALIBRATED"
    assert run.metrics["error_pass_diagnostics"]["reject_count"] == 3
    diag = run.metrics[DIAG]
    assert (diag["reject_count"], diag["error_pass_count"]) == (2, 0)
    assert diag["upper_95"] == pytest.approx(1 - 0.05**0.5)
    assert diag["evidence"] == "INSUFFICIENT_SAMPLE"
    baseline = run.report_hash
    actor = uuid4()
    gold.pop("d")
    with pytest.raises(AgentHubError):
        await service.check_drift(run.id, actor, Labels(labels={"a": "PASS"}))
    assert not run.drift_checks
    await service.check_drift(run.id, actor, Labels(labels={**gold, "a": "PASS", "b": "PASS"}))
    public = summary(run)
    drift = public["drift"]["metrics"]
    assert drift["error_pass_diagnostics"]["error_pass_count"] == 2
    assert drift[DIAG]["error_pass_count"] == 1
    assert drift[DIAG]["error_pass_rate"] == 0.5
    assert drift[DIAG]["upper_95"] == pytest.approx(0.95**0.5)
    assert "foo" not in str(public) and str(actor) not in str(public)
    assert report_hash(run) == baseline


@pytest.mark.asyncio
async def test_family_risk_does_not_replace_sample_admission():
    samples = [
        dict(
            key=str(i),
            prompt="same prompt",
            answer=str(i),
            split="HOLDOUT",
            family_id="one",
            prediction="PASS" if i == 0 or i >= 20 else "REJECT",
        )
        for i in range(40)
    ]
    service, run = await create(samples)
    labels = Labels(labels={str(i): "REJECT" if i < 20 else "PASS" for i in range(40)})
    for _ in range(2):
        await service.review(run.id, uuid4(), labels)
    await service.adjudicate(run.id, uuid4(), Labels(labels={}))
    assert run.status == "CALIBRATED"
    assert run.metrics["error_pass_rate"] == 0.05
    assert run.metrics[DIAG]["error_pass_rate"] == 1
    assert run.metrics[DIAG]["evidence"] == "OBSERVED_RATE_ABOVE_LIMIT"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_no_rejected_families_and_legacy_hash(legacy):
    samples = rows()
    if legacy:
        for item in samples:
            del item["family_id"]
            item["reference"] = None
        original = samples[3]["prompt"]
        samples[3]["prompt"] = samples[0]["prompt"]
        with pytest.raises(AgentHubError, match="normalized prompt"):
            await create(samples)
        samples[3]["prompt"] = original
    service, run = await create(samples)
    labels = Labels(labels={s["key"]: "PASS" for s in samples})
    for _ in range(2):
        await service.review(run.id, uuid4(), labels)
    await service.adjudicate(run.id, uuid4(), Labels(labels={}))
    if legacy:
        assert run.dataset_hash == canonical_json_hash(samples)
        assert run.review_set["samples"] == samples and "families" not in run.review_set
        assert DIAG not in run.metrics
    else:
        diag = run.metrics[DIAG]
        assert diag["reject_count"] == 0
        assert diag["upper_95"] is None and diag["error_pass_rate"] is None
        assert diag["evidence"] == "INSUFFICIENT_SAMPLE"
