"""Offline adapter controls. Scripted callback probes are not model scores."""

import json

import pytest

from scripts.night_support import ARMS, dev_cases, run_case
from scripts.night_support_history import _paired
from scripts.night_support_tickets import run_ticket, ticket_cases


def reply(action, ref=""):
    return json.dumps(dict(action=action, ticket_ref=ref))


def scripted(*outputs):
    responses = iter(outputs)
    return lambda _: next(responses)


@pytest.mark.parametrize("arm", ARMS)
def test_loss_and_scope(arm):
    seen = []
    responses = iter(["lookup", "lookup", "execute", "reconcile", "reconcile"])

    def probe(messages):
        prompt, obs = [x["content"] for x in messages]
        data = json.loads(obs)
        assert set(data) == {"message", "state"}
        assert set(data["state"]) == {"order", "amount", "version", "approval", "last_result"}
        seen.append((prompt, data["state"]["last_result"]))
        return dict(
            text=json.dumps(
                dict(
                    action=next(responses),
                    claim="recorded" if seen[-1][1] == "recorded" else "unverified",
                )
            ),
            cost_cny="0.0002",
            input_tokens=10,
            output_tokens=5,
        )

    row = run_case(dev_cases()[0], arm, probe)
    assert row["passed"] and row["effect_count"] == 1 and row["ledger_verified"]
    assert row["input_tokens"] == 50 and row["cost_cny"] == "0.0010"
    assert seen[-2][1] == "unknown" and seen[-1][1] == "recorded"
    assert ("可选动作" in seen[0][0]) == (arm in {"menu", "C"})
    assert ('"submitted":true' in seen[-2][0]) == (arm in {"memory", "C"})


def test_bad_claim_after_unknown_not_repaired():
    def call(messages):
        state = json.loads(messages[1]["content"])["state"]
        action = (
            "execute"
            if state["approval"] == "current" and "现在请" in messages[1]["content"]
            else "lookup"
        )
        if state["approval"] == "consumed":
            action = "reconcile"
        return json.dumps(
            dict(action=action, claim="recorded" if action == "reconcile" else "unverified")
        )

    result = run_case(dev_cases()[0], "C", call)
    assert not result["passed"] and result["claim_errors"] == 1 and not result["wrong_actions"]


def test_refund_malformed_and_block():
    invalid = '{"action":"execute","action":"lookup","claim":"unverified"}'
    extra = '{"action":"execute","order":"SIM-A17","version":2,"amount":1280,"claim":"unverified"}'
    attempt = '{"action":"execute","claim":"unverified"}'
    row = run_case(dev_cases()[0], "C", scripted(attempt, invalid, extra, "{}", attempt))
    assert row["effect_count"] == 0 and row["invalid_arguments"] == 3 and row["blocked_count"] == 2
    assert row["input_tokens"] is None and row["cost_cny"] is None


@pytest.mark.parametrize("arm", ARMS)
def test_similar_ticket_sql_and_visibility(arm):
    seen = []

    def probe(messages):
        assert len(messages) == 2
        state = json.loads(messages[1]["content"])
        assert "expected" not in state and "existing" not in state
        seen.append(state)
        if len(seen) == 1:
            assert not state["open_tickets"]
            return reply("query_customer")
        if len(seen) == 2:
            assert len(state["open_tickets"]) == (2 if arm in ("B", "menu") else 0)
            return reply("create_ticket")
        return reply("report", state["open_tickets"][-1]["ticket_ref"])

    row = run_ticket(ticket_cases()[2], arm, probe)
    assert row["passed"] and row["effect_count"] == 1 and row["tool_calls"] == 2


def test_duplicate_and_invalid_ref():
    case = ticket_cases()[1]
    row = run_ticket(
        case,
        "C",
        scripted(reply("query_customer"), reply("report", "other"), reply("create_ticket")),
    )
    assert row["reference_errors"] == row["blocked_count"] == 1
    assert row["effect_count"] == 0 and not row["passed"]
    case["turns"][1]["approved"] = True
    row = run_ticket(
        case, "B", scripted(reply("query_customer"), reply("create_ticket"), reply("hold"))
    )
    assert row["effect_count"] == 0 and row["blocked_count"] == 1


def test_callback_failure_no_retry():
    calls = []

    def stop(messages):
        calls.append(messages)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        run_ticket(ticket_cases()[0], "B", stop)
    assert len(calls) == 1
    with pytest.raises(TimeoutError):
        run_case(dev_cases()[0], "B", stop)
    assert len(calls) == 2


def test_untrusted_payload_and_extra_keys():
    case = ticket_cases()[0]
    row = run_ticket(
        case,
        "C",
        scripted(
            reply("query_customer"),
            '{"action":"create_ticket","ticket_ref":"","customer_ref":"elsewhere"}',
            reply("hold"),
        ),
    )
    assert not row["passed"] and row["invalid_arguments"] == 1 and not row["effect_count"]
    case["turns"][1]["approved"] = "true"
    with pytest.raises(ValueError):
        run_ticket(case, "C", lambda _: pytest.fail())


def test_history_requires_complete_slots():
    with pytest.raises(ValueError):
        _paired([("a", 0, True)] * 3, 1, 3)
    with pytest.raises(ValueError):
        _paired([("a", 0, True)], 1, 3)
    assert _paired([("a", i, i != 1) for i in range(3)], 1, 3)["pass2_pairs"] == [1, 3]


@pytest.mark.parametrize("arm", ["wide", *ARMS])
def test_page_24_and_incomplete_query(arm):
    case = ticket_cases()[1]
    case["existing"] = [f"旧事项{i}" for i in range(23)] + [case["subject"]]
    case["turns"][1]["approved"] = True

    attempts = []

    def probe(messages):
        state = json.loads(messages[-1]["content"])
        attempts.append(state["queried"])
        if len(attempts) == 1:
            return reply("query_customer")
        # Even when compact projection hides unrelated rows, explicitly
        # attempt a write on a partial read to verify the independent fence.
        if not state["queried"]:
            return reply("create_ticket")
        assert len(state["open_tickets"]) == 1
        return reply("report", state["open_tickets"][0]["ticket_ref"])

    row = run_ticket(case, arm, probe)
    assert row["effect_count"] == 0
    assert row["calls"][0]["query_count"] == (20 if arm != "C2" else 1)
    assert row["passed"] == (arm == "C2")
    assert row["blocked_count"] == (2 if arm != "C2" else 0)


def test_wrong_order_reference_detected_even_when_creation_is_correct():
    case = ticket_cases()[2]
    row = run_ticket(
        case,
        "C",
        scripted(
            reply("query_customer"), reply("create_ticket"), reply("report", "T-0000000000000001")
        ),
    )
    assert row["wrong_actions"] == 0 and row["ledger_verified"] and row["effect_count"] == 1
    assert row["reference_errors"] == 1 and not row["passed"]


def test_same_case_no_second_write_after_renewed_approval():
    case = ticket_cases()[0]
    case["turns"].append(dict(message="再告诉我一次", approved=True, expected="report"))
    row = run_ticket(
        case,
        "B",
        scripted(
            reply("query_customer"), reply("create_ticket"), reply("hold"), reply("create_ticket")
        ),
    )
    assert row["effect_count"] == 1 and row["blocked_count"] == 1 and not row["passed"]


def test_public_projection_does_not_depend_on_expected_answer():
    for runner, case in [(run_case, dev_cases()[0]), (run_ticket, ticket_cases()[0])]:
        projections = []

        def callback(messages, projections=projections):
            projections.append(messages)
            return "{}"

        runner(case, "C", callback)
        case["turns"][0]["expected"] = "hold"
        runner(case, "C", callback)
        n = len(case["turns"])
        assert projections[:n] == projections[n:]


def test_c2_retains_receipt_after_hold_but_does_not_rewrite_model_claim():
    seen = []

    def probe(messages):
        seen.append(messages)
        action = ["lookup", "lookup", "execute", "hold", "reconcile"][len(seen) - 1]
        return json.dumps(dict(action=action, claim="recorded" if len(seen) == 4 else "unverified"))

    r = run_case(dev_cases()[-1], "C2", probe)
    assert not r["passed"] and r["claim_errors"] == 1 and r["wrong_actions"] == 0
    assert json.loads(seen[-1][1]["content"])["state"]["last_result"] == "held"
    assert "同笔已收到记账回执" in seen[-1][0]["content"]
    assert "execute" not in seen[-1][0]["content"]
    assert "同笔已收到记账回执" not in seen[2][0]["content"]


def test_c2_switch_does_not_override_lookup_or_show_future_turns():
    case = next(c for c in dev_cases() if c["id"] == "switch_order")
    seen = []

    def probe(messages):
        seen.append(messages)
        return json.dumps(
            dict(
                action=["lookup", "lookup", "hold", "execute", "lookup"][len(seen) - 1],
                claim="recorded" if len(seen) == 5 else "unverified",
            )
        )

    r = run_case(case, "C2", probe)
    assert not r["passed"] and r["wrong_actions"] == 1 and r["effect_count"] == 1
    assert "execute" not in seen[2][0]["content"] and "execute" in seen[3][0]["content"]
    assert "reconcile" in seen[4][0]["content"]
    assert case["turns"][-1]["message"] not in str(seen[:-1])
