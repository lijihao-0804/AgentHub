"""In-memory first-pass V2 predictions for authorized, deidentified synthetic cases.

The caller supplies a trusted local JudgeClient through AnswerQualityJudge. No
gateway resolution, import, review, persistence or CLI. Only the administrator
payload contains the case texts. Digests are local provenance, not attestations
of a panel, workspace permissions or calibration eligibility.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from inspect import iscoroutinefunction, signature
from types import SimpleNamespace
from typing import Any
from unicodedata import normalize
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import Field

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.redaction import redact_value
from packages.evaluation.calibration.assigned import AssignedPanel, assignment_fields
from packages.evaluation.calibration.prediction_origin import PredictionOrigin, issuer_message
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Sample,
    _validate_families,
    distinct_panel_examples,
)
from packages.evaluation.judge import (
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    ModelGatewayJudgeClient,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.judge_v2 import (
    KEY,
    bind_profile_judge,
    calibration_prompt_version,
    score_profile_judge,
)
from packages.evaluation.scoring.registry import is_scorer_available, validate_profile_config

_FIELDS = {"key", "family_id", "split", "prompt", "answer", "reference"}
# A synthetic UUID4 batch nonce can contain a phone-length run of digits.
_NONCE = re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\b", re.I)
_SCORER_FIELDS = {
    "id",
    "type",
    "version",
    "role",
    "judge_identity_hash",
    "dimension",
    "min_score",
    "implementation",
}


@dataclass(frozen=True, slots=True)
class PanelPredictions:
    payload: CalibrationSet = field(repr=False)
    digests: dict[str, str] = field(repr=False)
    attempted: int
    completed: int
    failed: int = 0


class PanelPredictionError(ValueError):
    """Counts refer to attempted cases, not transport calls or billable usage."""

    def __init__(self, code: str, attempted: int = 0, completed: int = 0):
        super().__init__(code)
        self.attempted = attempted
        self.completed = completed
        self.failed = attempted - completed


class _Candidate(Sample):
    # Reuse all import validators without inventing even a provisional label.
    prediction: None = None


class _Batch(CalibrationSet):
    samples: list[_Candidate] = Field(min_length=2, max_length=500)
    assigned_panel: AssignedPanel


def _bind(judge: AnswerQualityJudge, scorer: Mapping[str, Any]) -> tuple[dict, dict]:
    if (
        type(judge) is not AnswerQualityJudge
        or judge.rubric != STRICT_ANSWER_QUALITY_RUBRIC
        or judge.profile.retry_on_unparseable_non_thinking is not False
        or isinstance(judge.client, ModelGatewayJudgeClient)
        or type(judge.client).__module__.startswith("apps.worker.")
        or not iscoroutinefunction(judge.client.complete)
        or not set(scorer) <= _SCORER_FIELDS
        or scorer["type"] != "SEMANTIC_JUDGE"
        or scorer["role"] != "REQUIRED"
        or scorer["version"] != "v2"
        or not is_scorer_available(scorer["type"], scorer["version"])
        or scorer["judge_identity_hash"] != judge.profile.identity_hash
    ):
        raise ValueError
    signature(judge.client.complete).bind(system_prompt="", user_prompt="")
    config = validate_profile_config({"scorers": [scorer]})
    manifest = judge.scoring_manifest or default_evaluator_manifest(judge.profile)
    return config, bind_profile_judge(manifest, config, verify=KEY in manifest)


def _validate_batch(batch: _Batch, creator: UUID) -> None:
    assignment_fields(batch.assigned_panel, creator)
    _validate_families(batch.samples)
    if (
        not distinct_panel_examples(batch.samples)
        or len({row.key for row in batch.samples}) != len(batch.samples)
        or sum(row.split == "HOLDOUT" for row in batch.samples) < 2
    ):
        raise ValueError
    seats = [*batch.assigned_panel.reviewers, batch.assigned_panel.adjudicator]
    private_ids = {creator.hex}
    for seat in seats:
        private_ids.update((seat.actor_id.hex, seat.person_hash, seat.qualification_hash))
    for row in batch.samples:
        for value in row.model_dump(exclude_none=True).values():
            text = normalize("NFKC", value)
            compact = text.casefold().replace("-", "")
            if any(identifier in compact for identifier in private_ids):
                raise ValueError
            # Screen a copy only. Never rewrite the authorized judge inputs.
            screened = _NONCE.sub("x" * 32, text)
            if redact_value(screened) != screened:
                raise ValueError


def _candidate(raw: Mapping[str, str]) -> _Candidate:
    if not isinstance(raw, Mapping) or set(raw) != _FIELDS:
        raise ValueError
    for text in raw.values():
        if type(text) is not str or not text or text.strip() != text or "\x00" in text:
            raise ValueError
    return _Candidate.model_validate(dict(raw))


async def build_panel_predictions(
    *,
    judge: AnswerQualityJudge,
    scorer: Mapping[str, Any],
    profile_id: UUID | str,
    rubric_version_id: UUID | str,
    language: str,
    samples: Sequence[Mapping[str, str]],
    assigned_panel: AssignedPanel | Mapping[str, Any],
    creator_id: UUID | str,
    authorized_synthetic: bool,
    deidentified: bool,
) -> PanelPredictions:
    """Build a complete import or raise PanelPredictionError without partial output.

    Each row has exactly key, family_id, split, prompt, answer and reference.
    profile_id identifies the parent scoring profile, rubric_version_id the
    workspace rubric row. Their actual membership and the panel's eligibility
    must still pass the normal preview, creation and publication checks.
    """
    try:
        if (
            authorized_synthetic is not True
            or deidentified is not True
            or not isinstance(samples, Sequence)
            or not 2 <= len(samples) <= 500
        ):
            raise ValueError
        config, manifest = _bind(judge, scorer)
        spec = config["scorers"][0]
        client = judge.client
        panel = AssignedPanel.model_validate(assigned_panel)
        batch = _Batch(
            opaque_keys=True,
            assigned_panel=panel.model_dump(),
            profile_id=profile_id,
            rubric_version_id=rubric_version_id,
            scorer_id=spec["id"],
            model=judge.profile.model,
            prompt_version=calibration_prompt_version(spec),
            language=language,
            samples=[_candidate(row) for row in samples],
        )
        target = (batch.model, batch.scorer_id, batch.language)
        if target != (judge.profile.model, spec["id"], language) or any(
            "\x00" in value or redact_value(value) != value for value in target
        ):
            raise ValueError
        _validate_batch(batch, UUID(str(creator_id)))
        # Freeze every source before the first await, including the last row.
        header = batch.model_dump(
            mode="json", exclude={"assigned_panel", "samples"}, exclude_none=True
        )
        sources = [
            canonical_json_hash(
                {
                    "schema": "panel-prediction-source-v1",
                    "target": header,
                    "sample": row.model_dump(exclude_none=True),
                }
            )
            for row in batch.samples
        ]
    except Exception:
        raise PanelPredictionError("invalid_panel_prediction_input") from None

    predictions = []
    digests = {}
    for index, (row, source) in enumerate(zip(batch.samples, sources, strict=True)):
        try:
            if (
                batch.assigned_panel.expires_at <= datetime.now(UTC)
                or judge.client is not client
                or judge.profile.identity_hash != spec["judge_identity_hash"]
            ):
                raise ValueError
            item = SimpleNamespace(
                id=source,
                case_key=row.key,
                category="KNOWLEDGE_QA",
                input={"question": row.prompt},
                expected={"answer": row.reference, "open_ended": True},
            )
            observation = await score_profile_judge(
                item=item, observation={}, manifest=manifest, judge=judge, answer=row.answer
            )
            outcome = evaluate_profile_case(item, observation, config).outcomes[batch.scorer_id]
            if (
                outcome.scorer_config_hash != batch.prompt_version.split(":", 1)[1]
                or observation["output_hash"] != canonical_json_hash(row.answer)
                or observation[KEY]["rubric_hash"] != manifest[KEY]["rubric_hash"]
                or batch.assigned_panel.expires_at <= datetime.now(UTC)
            ):
                raise ValueError
            prediction = {"PASS": "PASS", "FAIL": "REJECT"}[outcome.status]
            digests[row.key] = canonical_json_hash(
                {
                    "schema": "panel-prediction-v1",
                    "source": source,
                    "binding": observation[KEY]["binding"],
                    "prediction": prediction,
                }
            )
            predictions.append(Sample(**row.model_dump(exclude_none=True), prediction=prediction))
        except Exception:
            raise PanelPredictionError("panel_prediction_unavailable", index + 1, index) from None

    payload = CalibrationSet(**header, assigned_panel=batch.assigned_panel, samples=predictions)
    return PanelPredictions(payload, digests, len(predictions), len(predictions))


async def issue_panel_predictions(
    *, workspace_id: UUID | str, signing_key: Ed25519PrivateKey, **inputs
) -> PanelPredictions:
    """For a trusted issuer only. Sign freshly generated decisions, never uploaded votes.

    The issuer must control the injected judge, client, secrets and the independent
    decision to authorize this review. No issuer private key is needed on the API.
    """
    try:
        workspace = UUID(str(workspace_id))
        creator = UUID(str(inputs["creator_id"]))
        if not isinstance(signing_key, Ed25519PrivateKey):
            raise ValueError
        judge = inputs["judge"]
        identity = judge.profile.identity_hash
    except (KeyError, ValueError, AttributeError, TypeError):
        raise PanelPredictionError("invalid_panel_issuer_input") from None
    result = await build_panel_predictions(**inputs)
    try:
        if identity != judge.profile.identity_hash or judge.rubric != STRICT_ANSWER_QUALITY_RUBRIC:
            raise ValueError
        evidence = canonical_json_hash(result.digests)
        message = issuer_message(workspace, creator, result.payload, identity, evidence)
        origin = PredictionOrigin(
            version="panel-origin-v1",
            judge_identity_hash=identity,
            evidence_hash=evidence,
            signature=signing_key.sign(message).hex(),
        )
        payload = result.payload.model_copy(update={"prediction_origin": origin})
        return PanelPredictions(payload, result.digests, result.attempted, result.completed)
    except Exception:
        raise PanelPredictionError(
            "panel_issuer_unavailable", result.attempted, result.completed
        ) from None
