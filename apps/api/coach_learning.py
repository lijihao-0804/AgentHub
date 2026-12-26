"""Wire validation only. A parsed grant still requires verification and request binding."""

from datetime import date as calendar_date
from typing import Annotated, Literal, Self, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from packages.core.project_material import MAX_PROJECT_CHARS, parse_material

_Count = Annotated[int, Field(ge=0, le=100_000_000)]
ProblemId = Annotated[int, Field(ge=1, le=100_000_000)]

_ProfileTopic = Literal[
    "AI算子与Agent手撕",
    "二分查找",
    "二叉树",
    "动态规划",
    "双指针",
    "哈希表",
    "回溯",
    "图论",
    "堆",
    "多维动态规划",
    "子串",
    "并发与工程手撕",
    "技巧",
    "普通数组",
    "栈",
    "滑动窗口",
    "矩阵",
    "贪心",
    "链表",
]
PROFILE_TOPICS = get_args(_ProfileTopic)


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


class _DatedSnapshot(_LearningModel):
    date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

    @field_validator("date")
    @classmethod
    def _check_date(cls, value: str) -> str:
        calendar_date.fromisoformat(value)
        return value


class LearningQueue(_DatedSnapshot):
    overdue: _Count
    due_today: _Count
    problem_ids: list[ProblemId] = Field(max_length=5)

    @model_validator(mode="after")
    def _check_problems(self) -> Self:
        size = len(self.problem_ids)
        if size != len(set(self.problem_ids)) or size > self.overdue + self.due_today:
            raise ValueError("Expected distinct problems within the due count.")
        return self


class LearningProfile(_DatedSnapshot):
    """Site-provided aggregates for a local calendar window ending on date."""

    days: Literal[1, 7, 30]
    goal: int = Field(ge=0, le=100_000)
    minutes: int = Field(ge=0, le=1_440)
    submits: _Count
    ac_submits: _Count
    previous_submits: _Count
    previous_ac_submits: _Count
    # Voluntary problem-level marks are independent of submission counts.
    independent: _Count
    assisted: _Count
    due: _Count
    topic: _ProfileTopic | Literal["none"]
    topic_submits: _Count
    topic_ac_submits: _Count
    error: Literal["none", "boundary", "logic", "implementation", "complexity", "syntax"]
    problem_id: ProblemId | None = None
    reason: Literal["none", "due", "weak", "practice"]

    @field_validator("days", "problem_id", mode="before")
    @classmethod
    def _strict_integer(cls, value: object) -> object:
        # Literal[1] also matches True and 1.0. Omission is valid for an ID, null is not.
        if type(value) is not int:
            raise ValueError("Expected an integer.")
        return value

    @model_validator(mode="after")
    def _check_totals(self) -> Self:
        if self.ac_submits > self.submits or self.previous_ac_submits > self.previous_submits:
            raise ValueError("Accepted submissions exceed total submissions.")
        if (self.topic == "none") != (self.topic_submits == 0):
            raise ValueError("A topic requires submission evidence.")
        # Both accepted and non-accepted submissions must be subsets of the period.
        topic_misses = self.topic_submits - self.topic_ac_submits
        if (
            self.topic_ac_submits > self.ac_submits
            or not 0 <= topic_misses <= self.submits - self.ac_submits
        ):
            raise ValueError("Topic submissions are inconsistent with period totals.")
        if (self.reason == "none") != (self.problem_id is None):
            raise ValueError("A recommendation requires both a problem and a reason.")
        if self.reason == "due" and not self.due:
            raise ValueError("A due recommendation requires a due problem.")
        if self.reason == "weak" and not topic_misses:
            raise ValueError("A weak recommendation requires an unsuccessful topic submission.")
        return self


class ProjectMaterial(_LearningModel):
    material: str = Field(min_length=1, max_length=MAX_PROJECT_CHARS, repr=False)
    # Opaque, signed by the site. Used for retry identity only. A renewed
    # grant for the same scope must not depend on a rotating site locator.
    scope_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)

    @field_validator("scope_digest", mode="before")
    @classmethod
    def _provided_scope(cls, value: object) -> object:
        if value is None:
            raise ValueError("Omit the scope for a non-repository brief.")
        return value

    @field_validator("material")
    @classmethod
    def _check_sources(cls, value: str) -> str:
        parse_material(value)
        return value  # The signature covers the exact site string, including whitespace.


class LearningFacts(_LearningModel):
    progress: LearningProgress | None = None
    queue: LearningQueue | None = None
    profile: LearningProfile | None = Field(default=None, repr=False)
    project: ProjectMaterial | None = Field(default=None, repr=False)

    @field_validator("progress", "queue", "profile", "project", mode="before")
    @classmethod
    def _reject_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("Omit unavailable facts.")
        return value

    @model_validator(mode="after")
    def _require_facts(self) -> Self:
        if self.profile is not None or self.project is not None:
            if len(self.model_fields_set) != 1:
                raise ValueError("A profile or project must be sent alone.")
        elif self.progress is None and self.queue is None:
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
