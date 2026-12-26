"""Strict wire format for a Coach turn and its optional, turn-local evidence."""

import re
import unicodedata
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apps.api.coach_learning import LearningGrant, ProblemId
from packages.core.interactive import normalize_view, valid_label
from packages.core.project_material import PROJECT_REQUEST, contains_source


def scan_variants(value: str) -> tuple[str, ...]:
    """Keep raw boundaries too. Removing an invisible separator can join two words."""
    text = unicodedata.normalize("NFKC", value)
    normalized = "".join(char for char in text if unicodedata.category(char) != "Cf")
    return (value,) if normalized == value else (value, normalized)


class _CoachInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @field_validator("*")
    @classmethod
    def _require_value(cls, value: object) -> object:
        # Optional fields must be omitted when absent. Preserve code indentation.
        if value is None or (
            isinstance(value, str)
            and (
                "\x00" in value
                or not any(
                    not char.isspace() and unicodedata.category(char) != "Cf" for char in value
                )
            )
        ):
            raise ValueError("Expected a non-empty value.")
        # The signed LearningGrant is a separate model. Check all unsigned
        # strings here, including page excerpts, editor attachments and cues.
        # NFKC folds the source delimiter to ASCII. Never rewrite the payload.
        if (
            isinstance(value, str)
            and "【" in value
            and any(contains_source(variant.replace(":", "：")) for variant in scan_variants(value))
        ):
            raise ValueError("Project practice requires a current site grant.")
        return value


_PAGE_REFERENCE = re.compile(
    r"[a-z][a-z0-9+.-]{0,31}://|www\.|\b(?:mailto|file|javascript):|\bdata:[^\s,]*,"
    r"|(?:^|[\s\"'(<:：=,，。；、「『“‘])(?:[a-z]:[\\/]|\\\\|//\w|(?:\.{0,2}|~)[\\/][^\s/])"
    r"|(?<![a-z0-9_])(?:user|learner|student|subject|actor)[_ -]?(?:id|uuid|name)?[\"']?\s*[:：=]"
    r"|(?:用户|学员|学习者|学生)(?:名|编号|标识|ID)\s*[:：=]"
    r"|(?a:\b(?:conversation|thread|session|run|turn|account)[_ -]?(?:id|uuid)\b)[\"']?\s*[:=]"
    r"|(?a:(?<![a-z0-9])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![a-z0-9]))"
    r"|(?a:[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,253}\.[a-z]{2,})",
    re.IGNORECASE,
)


class CoachPageContext(_CoachInput):
    problem_id: ProblemId | None = None
    title: str | None = Field(default=None, max_length=200)
    heading: str | None = Field(default=None, max_length=300)
    selected_text: str | None = Field(default=None, max_length=2_000)
    chapter_excerpt: str | None = Field(default=None, max_length=2_000)
    public_notes: str | None = Field(default=None, max_length=1_500)

    @model_validator(mode="after")
    def _check_page(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Omit page_context when no page information is available.")
        for field in self.model_fields_set:
            value = getattr(self, field)
            if isinstance(value, str) and any(
                _PAGE_REFERENCE.search(s) for s in scan_variants(value)
            ):
                raise ValueError("Page references and learner identifiers are not allowed.")
        return self


class ViewEvent(_CoachInput):
    """Untrusted selection. The route must bind it to an authorized, completed Run."""

    run_id: str = Field(min_length=36, max_length=36, repr=False)
    block: int = Field(ge=0, le=3)
    frame: int = Field(ge=0, le=4095)
    sample: dict | None = Field(default=None, repr=False)
    cue: str | None = Field(default=None, max_length=120, repr=False)

    @field_validator("run_id")
    @classmethod
    def _canonical_id(cls, value: str) -> str:
        parsed = UUID(value)
        if not parsed.int or str(parsed) != value:
            raise ValueError("Expected a canonical non-nil Run UUID.")
        return value

    @field_validator("sample")
    @classmethod
    def _custom_example(cls, value: dict) -> dict:
        if (
            value.get("type") != "example"
            or value.get("kind") not in ("array", "binary_search", "sliding_window")
            or "input" not in value
        ):
            raise ValueError("Expected a complete custom example.")
        view = normalize_view({"v": 1, "blocks": [value]})
        if view is None:
            raise ValueError("Invalid custom example.")
        return view["blocks"][0]

    @field_validator("cue")
    @classmethod
    def _safe_cue(cls, value: str) -> str:
        if not valid_label(value, 120):
            raise ValueError("Expected a plain animation cue.")
        return value

    @model_validator(mode="after")
    def _exclusive_context(self) -> Self:
        if self.sample is not None and self.cue is not None:
            raise ValueError("A selection cannot include both an example and an animation cue.")
        return self


class CoachTurn(_CoachInput):
    input_text: str = Field(min_length=1, max_length=12_000, repr=False)
    client_token: str = Field(pattern=r"^[a-f0-9]{32}$", repr=False)
    study_mode: Literal["auto", "hint", "review", "code"] = "auto"
    # The site advertises a renderer, never a selected component or layout.
    presentation: Literal["teaching-v1", "code-v1", "interactive-v1"] | None = None
    teaching_step: (
        Literal["orient", "key", "demo", "attempt", "feedback", "transfer", "solution"] | None
    ) = None
    practice_snapshot: str | None = Field(default=None, max_length=8_000, repr=False)
    page_context: CoachPageContext | None = Field(default=None, repr=False)
    learning_context: LearningGrant | None = Field(default=None, repr=False)
    view_event: ViewEvent | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def _check_capabilities(self) -> Self:
        project = self.learning_context and self.learning_context.facts.project
        if project is not None:
            if (
                self.input_text != PROJECT_REQUEST
                or self.study_mode != "auto"
                or self.model_fields_set
                - {"input_text", "client_token", "study_mode", "learning_context"}
            ):
                raise ValueError("Project practice requires a standalone public request.")
        elif self.input_text.strip() == PROJECT_REQUEST:
            raise ValueError("Project practice requires a current site grant.")
        if self.view_event is not None and (
            self.presentation != "interactive-v1"
            or self.study_mode != "auto"
            or self.page_context is not None
            or self.learning_context is not None
            or self.practice_snapshot is not None
            or self.teaching_step is not None
        ):
            raise ValueError("A view selection requires a standalone interactive auto turn.")
        if self.practice_snapshot is not None and self.study_mode != "code":
            raise ValueError("practice_snapshot requires code mode.")
        if self.teaching_step is not None and (
            self.study_mode != "hint" or self.learning_context is not None
        ):
            raise ValueError("A teaching step requires hint mode without a learning grant.")
        if self.presentation == "code-v1" and (
            self.practice_snapshot is None or self.learning_context is not None
        ):
            raise ValueError("Line review requires a source attachment without a learning grant.")
        if self.presentation == "interactive-v1":
            page = self.page_context
            if (
                (self.study_mode, self.teaching_step) not in {("auto", None), ("hint", "demo")}
                or self.learning_context is not None
                or self.practice_snapshot is not None
                or (
                    page is not None
                    and (page.selected_text is not None or page.chapter_excerpt is not None)
                )
            ):
                raise ValueError("Interactive views require auto or hint/demo with public context.")
        if (
            self.learning_context is not None
            and self.learning_context.facts.profile is not None
            and (
                self.study_mode != "auto"
                or self.presentation is not None
                or self.page_context is not None
                or self.practice_snapshot is not None
                or self.teaching_step is not None
            )
        ):
            raise ValueError("A learning profile is a standalone, text-only request.")
        return self

    def evidence(self) -> dict:
        return self.model_dump(
            include={"study_mode", "teaching_step", "practice_snapshot", "page_context"},
            exclude_defaults=True,
        )
