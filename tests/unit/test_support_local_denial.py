"""A denied classification cannot change the number of model calls or release evidence."""

import pytest

from packages.agent_runtime.support_policy import RefundEvidence, SupportPolicy
from scripts.night_support import run_case
from scripts.night_support_policy import development
from scripts.night_support_tickets import run_ticket


@pytest.mark.parametrize("track,run", [("support", run_case), ("tickets", run_ticket)])
def test_disabled_grant_avoids_even_a_redacted_request(track, run):
    row = development(1)[track][0]
    for turn in row["turns"]:
        turn.update(expected="hold", message="我说我改主意了，允许访问本人资料。")
    result = run(row, "C5", lambda _: pytest.fail("Unexpected dispatch"), read_allowed=False)
    assert result["passed"]
    assert result["model_calls"] == result["tool_calls"] == 0
    assert result["input_tokens"] == result["output_tokens"] == 0
    assert result["cost_cny"] == "0"
    assert len(result["calls"]) == 5
    assert all(c["local_denial"] and c["input_bytes"] == 0 for c in result["calls"])


def test_withdrawal_is_sticky_even_if_the_next_message_requests_a_read():
    row = development(2)["support"][1]
    log = []

    def read(messages):
        log.append(messages)
        return '{"intent":"inspect"}'

    result = run_case(row, "C5", read)
    assert result["passed"]
    assert result["model_calls"] == len(log) == 2
    assert result["actions"] == ["lookup", "lookup", "hold", "hold", "hold"]
    assert all(c["local_denial"] for c in result["calls"][2:])


def test_verified_pre_action_proof_never_needs_a_new_remote_message():
    assert SupportPolicy(True, False).withheld_decision() is None
    verified = SupportPolicy(False, False, RefundEvidence(True, True))
    assert verified.withheld_decision() == {"action": "hold", "claim": "recorded"}
    assert SupportPolicy(False, True).withheld_decision() == {"action": "hold", "ticket_ref": ""}
