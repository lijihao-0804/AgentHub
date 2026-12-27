"""Resolve an evaluation goal without executing, publishing or reading any case content."""

from __future__ import annotations

import re
import unicodedata
from functools import partial
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from apps.api.dependencies import get_db_session_factory
from apps.api.knowledge_dependencies import (
    get_agent_run_workspace_context,
    get_citation_qa_generator,
)
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.redaction import redact_value
from packages.evaluation.intent import OBJECTIVES
from packages.evaluation.intent_service import plan_evaluation
from packages.memory.admission import sensitive_memory_text

router = APIRouter()
_context = Depends(get_agent_run_workspace_context)


class PlanIntent(BaseModel):
    """Exactly one route: describe a goal, or select an explicit catalog option."""

    model_config = ConfigDict(extra="forbid")
    goal: StrictStr | None = Field(default=None, min_length=1, max_length=400, repr=False)
    choice: StrictStr | None = Field(default=None, min_length=1, max_length=48)
    model_profile_id: UUID | None = None
    model_consent: StrictBool = False

    @model_validator(mode="after")
    def validate_source(self):
        if (self.goal is None) == (self.choice is None):
            raise ValueError("Select a task or describe your goal.")
        if self.choice is not None and self.choice not in OBJECTIVES:
            raise ValueError("Unknown evaluation task.")
        if self.model_consent != (self.model_profile_id is not None) or (
            self.model_consent and self.goal is None
        ):
            raise ValueError("Model use requires a goal, profile and consent.")
        if self.goal is not None:
            text = unicodedata.normalize("NFKC", self.goal).strip()
            if (
                not text
                or len(text) > 400
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in text)
                or redact_value(text) != text
                or sensitive_memory_text(text)
                or re.search(r"[\w.+-]+@[\w.-]+\.\w+|https?://|(?<!\d)\d{11,}(?!\d)", text, re.I)
            ):
                raise ValueError("Enter a short goal without credentials or personal details.")
        return self


async def _recheck(request: Request) -> None:
    # Installed by get_agent_run_workspace_context. Fail closed on a missing guard.
    check = getattr(request.state, "check_run_delivery", None)
    try:
        if check is not None and await check():
            return
    except AgentHubError as exc:
        if exc.status_code not in (401, 403, 404):
            raise
    # A 401 here might cause the browser to replay a paid classification.
    # Initial authentication still reports 401 before entering this endpoint.
    raise AgentHubError("FORBIDDEN", "Evaluation access changed.", 403)


@router.post("/intent-plan")
async def plan_intent(
    workspace_id: UUID,
    body: PlanIntent,
    request: Request,
    response: Response,
    context: WorkspaceExecutionContext = _context,
) -> dict:
    """Plan only. Explicit profile creation and all formal experiments remain separate."""
    if (
        not context.user_id
        or str(workspace_id) != context.workspace_id
        or not {EVALUATION_MANAGE, "workspace_read", "agent_run"}.issubset(context.permissions)
    ):
        raise AgentHubError("FORBIDDEN", "Cannot plan evaluations in this workspace.", 403)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await plan_evaluation(
            context=context,
            goal=body.goal,
            choice=body.choice,
            model_profile_id=body.model_profile_id if body.model_consent else None,
            session_factory=get_db_session_factory(request),
            generator_factory=partial(get_citation_qa_generator, request),
            recheck=partial(_recheck, request),
        )
    except AgentHubError as exc:
        # A post-authentication 401 would make the browser replay a possible paid call.
        if exc.status_code == 401:
            raise AgentHubError("FORBIDDEN", "Evaluation access changed.", 403) from None
        raise
