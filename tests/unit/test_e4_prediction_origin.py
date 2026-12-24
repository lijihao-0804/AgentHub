"""A calibration result includes a claim from a separate, trusted local issuer."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from packages.evaluation.calibration.prediction_origin import issuer_required, valid_import
from packages.evaluation.calibration.reviews import CalibrationSet
from scripts.eval4_panel_predictions import PanelPredictionError, issue_panel_predictions
from tests.unit.test_e4_panel_predictions import STRICT
from tests.unit.test_e4_panel_predictions import params as batch_fixture

params = batch_fixture
_ENV = "AGENTHUB_PANEL_PUBLIC_KEYS"


@pytest.mark.parametrize("raw", ["not-json", "[]", '{"unknown":false}', "{}", "", None])
def test_trust_map_never_disables_policy_on_decode_errors(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv(_ENV, raw)
    else:
        monkeypatch.delenv(_ENV, raising=False)
    assert issuer_required(uuid4()) is (raw not in (None, "{}"))


@pytest.mark.asyncio
async def test_origin_binds_the_whole_logical_batch_before_and_after_blinding(params, monkeypatch):
    ws, other = uuid4(), uuid4()
    actor = params["creator_id"]
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    monkeypatch.setenv(_ENV, json.dumps({str(ws): public, str(other): public}))
    assert issuer_required(ws) and not issuer_required(uuid4())
    issued = await issue_panel_predictions(workspace_id=ws, signing_key=key, **params)
    assert issued.completed == issued.attempted == 3
    rubric = dict(
        name=STRICT.rubric_id,
        version=str(STRICT.rubric_version),
        dimensions={d.name: d.guidance for d in STRICT.dimensions},
        reference_required=True,
    )
    data = issued.payload.model_dump(mode="json", exclude_none=True)
    assert valid_import(ws, actor, issued.payload, rubric)
    assert not valid_import(other, actor, issued.payload, rubric)
    assert not valid_import(ws, uuid4(), issued.payload, rubric)
    assert not valid_import(ws, actor, issued.payload, dict(rubric, reference_required=False))
    assert not valid_import(ws, actor, issued.payload, dict(rubric, dimensions={}))
    # Public keys and permutations are replaced before voting. Their association
    # with prompt, family, answer, reference, split and prediction is preserved.
    data["samples"].reverse()
    for s in data["samples"]:
        s["key"] = uuid4().hex

    def accepted(body):
        return valid_import(ws, actor, CalibrationSet.model_validate(body), rubric)

    assert accepted(data)
    for field, bad in {
        "scorer_id": "another",
        "profile_id": uuid4(),
        "rubric_version_id": uuid4(),
        "language": "other",
        "model": "other",
        "model_profile_id": uuid4(),
        "opaque_keys": False,
        "prompt_version": "answer-quality-v2:" + "5" * 64,
    }.items():
        assert not accepted(dict(data, **{field: bad})), field
    for part, value in [
        ("answer", "other"),
        ("prompt", "other"),
        ("reference", "other"),
        ("family_id", "other"),
        ("split", "HOLDOUT"),
        ("prediction", "REJECT"),
    ]:
        mutated = deepcopy(data)
        assert mutated["samples"][0][part] != value
        mutated["samples"][0][part] = value
        assert not accepted(mutated), part
    for part, n in [("judge_identity_hash", 64), ("evidence_hash", 64), ("signature", 128)]:
        changed = deepcopy(data)
        changed["prediction_origin"][part] = "a" * n
        assert not accepted(changed), part
    assert not accepted(dict(data, samples=data["samples"][:-1]))
    mutated = deepcopy(data)
    mutated["assigned_panel"]["reviewers"][0]["qualification_hash"] = "3" * 64
    assert not accepted(mutated)
    for raw in [
        "",
        "[]",
        "{}",
        f'{{"{ws}":"{public}","{ws}":"{public}"}}',
        json.dumps({str(ws): "invalid"}),
        json.dumps({str(ws): "a" * 64}),
    ]:
        monkeypatch.setenv(_ENV, raw)
        assert not accepted(data)


@pytest.mark.asyncio
async def test_cannot_use_supplied_prediction_or_unusable_issuer(params):
    for ws, key in [(uuid4(), "invalid"), ("invalid", Ed25519PrivateKey.generate())]:
        with pytest.raises(PanelPredictionError) as exc:
            await issue_panel_predictions(workspace_id=ws, signing_key=key, **params)
        assert exc.value.attempted == 0
    params["samples"][1]["prediction"] = "PASS"
    with pytest.raises(PanelPredictionError):
        await issue_panel_predictions(
            workspace_id=uuid4(), signing_key=Ed25519PrivateKey.generate(), **params
        )
    params["judge"].client.complete.assert_not_called()
