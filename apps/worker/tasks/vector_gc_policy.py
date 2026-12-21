"""Workspace opt-in shared by Beat and worker."""

import os
from typing import Annotated
from uuid import UUID

from pydantic import Field, TypeAdapter

_POLICY = TypeAdapter(dict[UUID, Annotated[str, Field(pattern=r"^(dry_run|[a-f0-9]{64})$")]])


def gc_policy() -> dict[UUID, str]:
    return _POLICY.validate_json(os.environ.get("AGENTHUB_VECTOR_GC", "{}"))
