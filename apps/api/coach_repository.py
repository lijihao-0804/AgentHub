"""One anonymous, expiring candidate set. Only the site can resolve the codes."""

import json
import time
from typing import Annotated, Literal

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from packages.agent_runtime.context_budget import ContextBudgetPolicy, ContextCategory
from packages.core.errors.exceptions import AgentHubError
from packages.core.repository_choice import Evidence, select_repository
from packages.model_gateway.contracts import ModelMessage

Code = Annotated[str, Field(pattern=r"^R(?:0[1-9]|1[0-9]|20)$")]
Bin = Annotated[int, Field(ge=0, le=3)]
Language = Literal[
    "python",
    "java",
    "javascript",
    "typescript",
    "go",
    "rust",
    "c",
    "cpp",
    "csharp",
    "kotlin",
    "swift",
    "php",
    "ruby",
    "scala",
    "dart",
    "shell",
    "vue",
    "html",
]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Candidate(_Closed):
    code: Code
    language: Language | Literal["other", "unknown"]
    size: Bin | None = None
    recent: Bin | None = None
    commits: Bin | None = None
    prs: Bin | None = None
    tests: Bin | None = None
    push_rank: Annotated[int, Field(strict=True, ge=1, le=20)] | None = None

    def evidence(self) -> Evidence | None:
        # Size can establish non-emptiness but is not a measure of quality.
        # Missing evidence adds no support. Never infer it from a language.
        if self.size == 0:
            return None
        if not (self.commits or self.prs or self.tests or (self.size and self.recent is not None)):
            return None
        return Evidence(self.recent or 0, self.commits or 0, self.prs or 0, self.tests or 0)


class Snapshot(_Closed):
    expires_at: int
    candidates: list[Candidate] = Field(min_length=1, max_length=20)
    target_language: Language | None = None
    tie_break: Literal["latest_push"] | None = None

    def check_current(self) -> None:
        if not 0 < self.expires_at - int(time.time()) <= 120:
            raise _invalid()
        # A code must resolve to exactly one candidate in the whole snapshot,
        # even if a language filter would hide the other occurrence.
        if len({row.code for row in self.candidates}) != len(self.candidates):
            raise _invalid()


class Recommendation(_Closed):
    decision: Literal["recommend"] = "recommend"
    candidate: Code
    reason: Literal["evidence", "latest_push"] = "evidence"


class Clarification(_Closed):
    decision: Literal["clarify"] = "clarify"
    candidate: None = None
    reason: Literal["insufficient", "ambiguous", "no_match"]


def _invalid() -> AgentHubError:
    return AgentHubError("VALIDATION_ERROR", "Request validation failed.", 422)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs) or None in obj.values():
        raise _invalid()
    return obj


async def read_snapshot(request: Request) -> Snapshot:
    """Bound bytes before decoding and reject duplicate keys at every depth."""
    types = request.headers.getlist("content-type")
    if (
        request.scope.get("query_string")
        or any(name in request.headers for name in ("cookie", "origin", "content-encoding"))
        or len(types) != 1
        or types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        raise _invalid()
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 4096:
            raise _invalid()
        body.extend(part)
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
        snapshot = Snapshot.model_validate(data)
    except (ValueError, RecursionError):
        raise _invalid() from None
    snapshot.check_current()
    return snapshot


def recommend(snapshot: Snapshot, budget: ContextBudgetPolicy) -> Recommendation | Clarification:
    """Return advice for this snapshot only. The site owns mapping and read authorization."""
    snapshot.check_current()
    matching = [
        row
        for row in snapshot.candidates
        if not snapshot.target_language or row.language == snapshot.target_language
    ]
    if not matching:
        return Clarification(reason="no_match")
    rows = [(row, stats) for row in matching if (stats := row.evidence()) is not None]
    if not rows:
        return Clarification(reason="insufficient")
    # Admit all rows together. Dropping a competitor could change the decision.
    vectors = tuple(stats for _, stats in rows)
    item = ModelMessage(role="user", content=json.dumps(vectors, separators=(",", ":")))
    admitted = budget.admit([item], categories=[ContextCategory.CURRENT_USER_TASK])
    if admitted.messages != (item,):
        raise AgentHubError("COACH_UNAVAILABLE", "Coach is unavailable.", 503)
    # Never impute missing push times or let an ordinal add model evidence.
    ranks = (
        tuple(row.push_rank for row, _ in rows if row.push_rank is not None)
        if snapshot.tie_break == "latest_push"
        else ()
    )
    result = select_repository(vectors, push_ranks=ranks)
    snapshot.check_current()
    if result.reason in ("ambiguous", "insufficient"):
        return Clarification(reason=result.reason)
    assert result.index is not None
    return Recommendation(candidate=rows[result.index][0].code, reason=result.reason)
