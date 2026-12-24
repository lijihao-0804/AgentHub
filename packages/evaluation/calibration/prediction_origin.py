"""Recheck appointed predictions without retaining the producer's item identifiers.

An authorized independent issuer vouches for its local judge and observations.
Neither a signature nor a complete ballot proves the signer's independence.
Only the verifier's workspace public keys belong on the platform.
"""

import os
import re
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.canonical.json_parse import load_unique_json
from packages.evaluation.calibration.assigned import Digest

_ENV = "AGENTHUB_PANEL_PUBLIC_KEYS"
_CONFIG = ("profile_id", "scorer_id", "prompt_version", "language", "model")
_HEADER = "panel-origin-v1"


class PredictionOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal["panel-origin-v1"]
    judge_identity_hash: Digest
    evidence_hash: Digest
    signature: str = Field(strict=True, pattern="^[0-9a-f]{128}$")


def _statement(workspace_id, actor, rubric_id, panel, config, items, judge_hash, evidence_hash):
    # Rows are rekeyed and shuffled before storage. Sign the complete semantic
    # multiset, including family, split, reference and prediction in each row.
    rows = sorted(
        canonical_json_hash({k: v for k, v in item.items() if k != "key"}) for item in items
    )
    return canonical_json(
        {
            "version": _HEADER,
            "workspace": str(workspace_id),
            "creator": str(actor),
            "rubric": str(rubric_id),
            "assignment": panel,
            "target": {k: config[k] for k in _CONFIG},
            "content": rows,
            "judge_identity_hash": judge_hash,
            "evidence_hash": evidence_hash,
        }
    ).encode("utf-8")


def issuer_message(
    workspace_id: UUID, creator_id: UUID, payload, judge_hash: str, evidence_hash: str
) -> bytes:
    data = payload.model_dump(mode="json")
    if (
        data["model_profile_id"] is not None
        or data["assigned_panel"] is None
        or not data["opaque_keys"]
        or not re.fullmatch("answer-quality-v2:[0-9a-f]{64}", data["prompt_version"])
    ):
        raise ValueError("Expected appointed offline judge predictions")
    return _statement(
        workspace_id,
        creator_id,
        payload.rubric_version_id,
        data["assigned_panel"],
        data,
        data["samples"],
        judge_hash,
        evidence_hash,
    )


def _keys() -> dict:
    mapping = load_unique_json(os.environ.get(_ENV, "{}"))
    if not isinstance(mapping, dict) or any(str(UUID(k)) != k for k in mapping):
        raise ValueError("Invalid panel issuer configuration")
    return mapping


def issuer_required(workspace_id: UUID) -> bool:
    """In enrolled workspaces a plain import cannot replace the signed panel."""
    try:
        return str(workspace_id) in _keys()
    except (AttributeError, ValueError, TypeError, RecursionError):
        # Do not treat a broken trust configuration as a legacy workspace.
        return True


def _verify(workspace_id, origin, message, rubric):
    from packages.evaluation.judge import STRICT_ANSWER_QUALITY_RUBRIC as strict

    if (
        rubric["name"] != strict.rubric_id
        or rubric["version"] != str(strict.rubric_version)
        or rubric["dimensions"] != {d.name: d.guidance for d in strict.dimensions}
        or rubric["reference_required"] is not True
    ):
        raise ValueError("The signed prediction rubric does not match")
    raw = _keys().get(str(workspace_id))
    if not isinstance(raw, str) or not re.fullmatch("[0-9a-f]{64}", raw):
        raise ValueError("Missing appointed issuer")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(raw)).verify(
        bytes.fromhex(origin.signature), message
    )


_ERRORS = (AttributeError, ValueError, TypeError, KeyError, InvalidSignature, RecursionError)


def valid_import(workspace_id: UUID, creator_id: UUID, payload, rubric: dict) -> bool:
    try:
        origin = payload.prediction_origin
        message = issuer_message(
            workspace_id, creator_id, payload, origin.judge_identity_hash, origin.evidence_hash
        )
        _verify(workspace_id, origin, message, rubric)
        return True
    except _ERRORS:
        return False


def verified_for_scorer(run, spec: dict) -> bool:
    """Check again at release and admission under the currently trusted issuer."""
    try:
        data, config = run.review_set, run.judge_config
        origin = PredictionOrigin.model_validate(data["prediction_origin"])
        if (
            spec["judge_identity_hash"] != origin.judge_identity_hash
            or spec["type"] != "SEMANTIC_JUDGE"
            or spec["version"] != "v2"
            or spec["role"] != "REQUIRED"
            or config.get("model_profile_id") is not None
            or config.get("execution_hash")
            or config.get("scorer_version") != "v1"
        ):
            return False
        items = [{**row, "family_id": data["families"][row["key"]]} for row in data["samples"]]
        message = _statement(
            run.workspace_id,
            data["creator"],
            run.rubric_version_id,
            data["assigned_panel"],
            config,
            items,
            origin.judge_identity_hash,
            origin.evidence_hash,
        )
        _verify(run.workspace_id, origin, message, data["rubric"])
        return True
    except _ERRORS:
        return False
