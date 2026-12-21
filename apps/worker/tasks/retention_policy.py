"""Opt-in per-workspace Run history policy shared by beat and workers."""

import os
from typing import Annotated
from uuid import UUID

from pydantic import Field, TypeAdapter

_POLICY = TypeAdapter(dict[UUID, Annotated[int, Field(strict=True, ge=1, le=36500)]])


def retention_days() -> dict[UUID, int]:
    return _POLICY.validate_json(os.environ.get("AGENTHUB_RUN_RETENTION_DAYS", "{}"))
