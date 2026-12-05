"""R-01: the public experiment create schema cannot opt into legacy semantics."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.evaluation import EvaluationExperimentCreateRequest


def test_public_api_rejects_legacy_runtime_semantics() -> None:
    with pytest.raises(ValidationError):
        EvaluationExperimentCreateRequest.model_validate(
            {
                "name": "new experiment",
                "dataset_version_id": str(uuid4()),
                "split": "DEV",
                "purpose": "DEVELOPMENT",
                "legacy_runtime_semantics": True,
            }
        )
