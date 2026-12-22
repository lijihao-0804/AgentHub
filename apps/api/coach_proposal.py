"""Wire contracts for deterministic Coach suggestions. Only the site can execute them."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal, Self
from uuid import UUID, uuid5

from pydantic import (
    UUID5,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    TypeAdapter,
    model_validator,
)

from packages.core.errors.exceptions import AgentHubError

_ClientToken = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{32}$")]
_TOKEN = TypeAdapter(_ClientToken)


class ProposalRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    input_text: str = Field(min_length=1, max_length=300, pattern=r"\S")
    client_token: _ClientToken


class ProposalResponse(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, revalidate_instances="always"
    )

    thread_id: UUID
    proposal_id: UUID5
    tool_name: Literal[
        "pin_problem_for_tomorrow", "mark_problem", "set_daily_goal", "sync_leetcode"
    ]
    # frozen=True alone still lets callers change the proposed scope in place.
    arguments: Annotated[
        Mapping[str, int | str | bool],
        AfterValidator(MappingProxyType),
        PlainSerializer(dict, return_type=dict[str, int | str | bool]),
    ]

    @model_validator(mode="after")
    def _check_arguments(self) -> Self:
        args = self.arguments
        # Exact types matter: bool is an int subclass and full sync requires explicit consent.
        if self.tool_name == "sync_leetcode":
            valid = args.keys() == {"full"} and type(args["full"]) is bool
        elif self.tool_name == "set_daily_goal":
            rounds = args.get("rounds")
            valid = args.keys() == {"rounds"} and type(rounds) is int and 1 <= rounds <= 50
        else:
            problem = args.get("problem_id")
            valid = type(problem) is int and 1 <= problem <= 100_000_000
            if self.tool_name == "mark_problem":
                valid = (
                    valid
                    and args.keys() == {"problem_id", "mark"}
                    and args["mark"] in ("mastered", "reviewing", "weak", "clear")
                )
            else:
                valid = valid and args.keys() == {"problem_id"}
        if not valid or not self.thread_id.int:
            raise ValueError("Invalid Coach proposal.")
        return self


def make_proposal(
    *, thread_id: UUID, client_token: str, tool_name: str, arguments: dict
) -> ProposalResponse:
    """The caller reserves the semantic request before returning this stable reference."""
    try:
        token = _TOKEN.validate_python(client_token)
        if not isinstance(thread_id, UUID):
            raise ValueError
        return ProposalResponse.model_validate(
            {
                "thread_id": thread_id,
                "proposal_id": uuid5(thread_id, "coach-proposal-v1/" + token),
                "tool_name": tool_name,
                "arguments": arguments,
            }
        )
    except ValueError:
        raise AgentHubError("COACH_ACTION_UNSUPPORTED", "Unsupported Coach action.", 422) from None
