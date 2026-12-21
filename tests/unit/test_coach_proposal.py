"""Coach proposal contracts, independent of command parsing and site execution."""

from uuid import UUID, uuid4, uuid5

import pytest
from pydantic import ValidationError

from apps.api.coach_proposal import ProposalRequest, ProposalResponse, make_proposal
from packages.core.errors.exceptions import AgentHubError

THREAD = uuid4()
TOKEN = "0123456789abcdef" * 2
REQUEST = {"input_text": "把第146题加入明日学习计划", "client_token": TOKEN}
BASE = {"thread_id": THREAD, "client_token": TOKEN}


def test_request_preserves_command_for_exact_matching():
    assert ProposalRequest(**REQUEST).model_dump() == REQUEST
    for text in ("题", "题" * 300, " 同步LeetCode\n"):
        assert ProposalRequest(**(REQUEST | {"input_text": text})).input_text == text


@pytest.mark.parametrize(
    "change",
    [
        {"input_text": ""},
        {"input_text": "  "},
        {"input_text": "题" * 301},
        {"input_text": b"sync"},
        {"input_text": None},
        {"client_token": TOKEN.upper()},
        {"client_token": TOKEN[:-1]},
        {"client_token": TOKEN + "\n"},
        {"client_token": TOKEN.encode()},
        {"client_token": "g" * 32},
        {"page_context": {}},
        {"practice_snapshot": None},
        {"learning_context": {}},
        {"tool_name": "sync_leetcode"},
        {"history": []},
        {"arguments": {"full": True}},
        {"provider_call_id": "id"},
    ],
)
def test_request_rejects_extra_or_invalid_input(change):
    with pytest.raises(ValidationError):
        ProposalRequest.model_validate(REQUEST | change)


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("pin_problem_for_tomorrow", {"problem_id": 1}),
        ("pin_problem_for_tomorrow", {"problem_id": 100_000_000}),
        *(
            ("mark_problem", {"problem_id": 146, "mark": mark})
            for mark in ("weak", "mastered", "reviewing", "clear")
        ),
        ("set_daily_goal", {"rounds": 1}),
        ("set_daily_goal", {"rounds": 50}),
        ("sync_leetcode", {"full": False}),
        ("sync_leetcode", {"full": True}),
    ],
)
def test_allowlisted_response_only(tool, args):
    proposal = make_proposal(**BASE, tool_name=tool, arguments=args)
    assert proposal.model_dump(mode="json") == {
        "thread_id": str(THREAD),
        "proposal_id": str(uuid5(THREAD, "coach-proposal-v1/" + TOKEN)),
        "tool_name": tool,
        "arguments": args,
    }
    assert ProposalResponse.model_validate_json(proposal.model_dump_json()) == proposal


def test_identity_scoped_to_thread_and_token_only():
    action = {"tool_name": "set_daily_goal", "arguments": {"rounds": 3}}
    original = make_proposal(**BASE, **action)
    assert make_proposal(**BASE, **action) == original
    for change in ({"thread_id": uuid4()}, {"client_token": uuid4().hex}):
        assert make_proposal(**(BASE | change), **action).proposal_id != original.proposal_id
    action["arguments"]["rounds"] = 4
    assert original.arguments == {"rounds": 3}
    assert make_proposal(**BASE, **action).proposal_id == original.proposal_id


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("execute", {"full": True}),
        ("sync_leetcode ", {"full": True}),
        ("sync_leetcode", {}),
        ("sync_leetcode", {"full": 1}),
        ("sync_leetcode", {"full": 0}),
        ("sync_leetcode", {"full": "false"}),
        ("sync_leetcode", {"full": False, "force": True}),
        ("pin_problem_for_tomorrow", {"problem_id": True}),
        ("pin_problem_for_tomorrow", {"problem_id": 0}),
        ("pin_problem_for_tomorrow", {"problem_id": 100_000_001}),
        ("pin_problem_for_tomorrow", {"problem_id": 1, "mark": "weak"}),
        ("mark_problem", {"problem_id": 1}),
        ("mark_problem", {"problem_id": 1, "mark": "other"}),
        ("mark_problem", {"problem_id": "146", "mark": "weak"}),
        ("mark_problem", {"problem_id": 146, "mark": "weak", "actor": "x"}),
        ("set_daily_goal", {"rounds": 0}),
        ("set_daily_goal", {"rounds": 51}),
        ("set_daily_goal", {"rounds": True}),
        ("set_daily_goal", {"rounds": 3.0}),
        ("set_daily_goal", {"rounds": "3"}),
        ("set_daily_goal", {"rounds": [3]}),
        ("set_daily_goal", {"rounds": 3, "full": False}),
        ("set_daily_goal", None),
    ],
)
def test_invalid_action_rejected_by_factory_and_response(tool, args):
    with pytest.raises(AgentHubError) as error:
        make_proposal(**BASE, tool_name=tool, arguments=args)
    assert (error.value.status_code, error.value.code) == (422, "COACH_ACTION_UNSUPPORTED")
    with pytest.raises(ValidationError):
        ProposalResponse(
            thread_id=THREAD, proposal_id=uuid5(THREAD, TOKEN), tool_name=tool, arguments=args
        )


@pytest.mark.parametrize(
    "change",
    [
        {"thread_id": UUID(int=0)},
        {"thread_id": str(THREAD)},
        {"client_token": TOKEN.upper()},
        {"client_token": b"x" * 32},
        {"client_token": None},
    ],
)
def test_factory_checks_identity_without_request_model(change):
    with pytest.raises(AgentHubError) as error:
        make_proposal(**(BASE | change), tool_name="sync_leetcode", arguments={"full": False})
    assert error.value.status_code == 422


def test_response_excludes_execution_metadata_and_non_v5_ids():
    data = make_proposal(**BASE, tool_name="sync_leetcode", arguments={"full": True}).model_dump()
    for change in ({"action_id": uuid4()}, {"client_token": TOKEN}, {"proposal_id": uuid4()}):
        with pytest.raises(ValidationError):
            ProposalResponse.model_validate(data | change)
