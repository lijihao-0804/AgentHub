"""Wire validation only. A parsed grant still requires verification and request binding."""

from datetime import date as calendar_date
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_Count = Annotated[int, Field(ge=0, le=100_000_000)]
ProblemId = Annotated[int, Field(ge=1, le=100_000_000)]


class _LearningModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class LearningProgress(_LearningModel):
    problem_id: ProblemId
    rounds: _Count
    submits: _Count
    ac_submits: _Count

    @model_validator(mode="after")
    def _check_submissions(self) -> Self:
        if self.ac_submits > self.submits:
            raise ValueError("Accepted submissions exceed total submissions.")
        return self


class LearningQueue(_LearningModel):
    date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    overdue: _Count
    due_today: _Count
    problem_ids: list[ProblemId] = Field(max_length=5)

    @field_validator("date")
    @classmethod
    def _check_date(cls, value: str) -> str:
        calendar_date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _check_problems(self) -> Self:
        size = len(self.problem_ids)
        if size != len(set(self.problem_ids)) or size > self.overdue + self.due_today:
            raise ValueError("Expected distinct problems within the due count.")
        return self


class LearningFacts(_LearningModel):
    progress: LearningProgress | None = None
    queue: LearningQueue | None = None

    @field_validator("progress", "queue", mode="before")
    @classmethod
    def _reject_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("Omit unavailable facts.")
        return value

    @model_validator(mode="after")
    def _require_facts(self) -> Self:
        if self.progress is None and self.queue is None:
            raise ValueError("Expected at least one learning fact.")
        return self


class LearningGrant(_LearningModel):
    subject_id: str = Field(repr=False)
    conversation_id: str = Field(repr=False)
    client_token: str = Field(pattern=r"^[0-9a-f]{32}$", repr=False)
    issued_at: int
    expires_at: int
    facts: LearningFacts = Field(repr=False)
    signature: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)

    @field_validator("subject_id", "conversation_id")
    @classmethod
    def _check_uuid(cls, value: str) -> str:
        parsed = UUID(value)
        if not parsed.int or str(parsed) != value:
            raise ValueError("Expected a canonical non-nil UUID.")
        return value

    @model_validator(mode="after")
    def _check_lifetime(self) -> Self:
        if not 0 < self.expires_at - self.issued_at <= 90:
            raise ValueError("Grant lifetime must be between 1 and 90 seconds.")
        return self
