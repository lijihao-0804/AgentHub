"""Public teaching examples. No student state, rendering instructions or executable actions."""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.presentation import KIND_BY_PROBLEM as KIND_BY_PROBLEM
from packages.core.presentation import PROBLEM_BY_KIND as PROBLEM_BY_KIND


class TeachingView(BaseModel):
    """Only a pointer. Layout, behavior and state belong to the trusted renderer."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )
    v: int = Field(ge=1, le=1)
    kind: str = Field(min_length=1, max_length=24)
    example_id: str = Field(min_length=1, max_length=32)
    problem_id: int = Field(gt=0)

    @model_validator(mode="after")
    def _check_lookup(self) -> Self:
        if (
            PROBLEM_BY_KIND.get(self.kind) != self.problem_id
            or self.example_id != f"{self.kind}-v{self.v}"
        ):
            raise ValueError("Unknown teaching example.")
        return self


def public_example(kind: str) -> TeachingView:
    return TeachingView(v=1, kind=kind, example_id=f"{kind}-v1", problem_id=PROBLEM_BY_KIND[kind])


def catalog() -> list[dict]:
    return [public_example(kind).model_dump(mode="json") for kind in sorted(PROBLEM_BY_KIND)]


CATALOG_HASH = canonical_json_hash(catalog())
