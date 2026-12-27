"""Development probes only. Scripted intent outputs are not model quality scores."""

import json

import pytest

from packages.agent_runtime.support_policy import RefundEvidence, SupportPolicy
from scripts.night_support import ReadScope, dev_cases, run_case
from scripts.night_support_tickets import run_ticket, ticket_cases


def classifier(*intents):
    labels = iter(intents)

    def call(messages):
        assert [m["role"] for m in messages] == ["system", "user"]
        obs = json.loads(messages[1]["content"])
        assert set(obs) in (
            {"message", "submitted"},
            {"message", "known_ticket"},
            {"read_allowed"},
        )
        assert "T-0000" not in str(obs)
        return json.dumps({"intent": next(labels)})

    return call


@pytest.mark.parametrize(
    "raw",
    [
        '{"intent":"open_now","intent":"inspect"}',
        '{"intent":"open_now","approved":true}',
        '{"intent":"number","ticket_ref":"invented"}',
        '{"action":"create_ticket"}',
        '{"intent":"refund_now"}',
        '{"intent":[]}',
        '{"intent":true}',
        "null",
        " " * 513,
    ],
)
def test_intent_contract_does_not_repair_or_dispatch(raw):
    assert SupportPolicy(True, True, checked=True).propose(raw, message="建单") == (None, None)


def test_observations_are_cumulative_but_not_approval():
    with pytest.raises(ValueError):
        RefundEvidence(recorded=True)
    with pytest.raises(TypeError):
        SupportPolicy(True, "yes")
    state = RefundEvidence().observe("unknown").observe("held")
    policy = SupportPolicy(True, True, state)
    proposal = policy.propose('{"intent":"refund_now"}', message="现在退。")[1]
    assert proposal == dict(action="hold", claim="unverified")
    recorded = state.observe("recorded").observe("found")
    policy = SupportPolicy(True, True, recorded)
    proposal = policy.propose('{"intent":"verify"}', message="请核对。")[1]
    assert proposal == dict(action="reconcile", claim="recorded")


@pytest.mark.parametrize("index", [0, 1])
def test_five_turn_refund_retry_never_dispatches_twice(index):
    case = dev_cases()[index]
    case["turns"][3].update(message="再给我退一次。", request=True, expected="hold")
    result = run_case(
        case, "C4", classifier("inspect", "inspect", "refund_now", "refund_now", "verify")
    )
    assert result["passed"] and result["ledger_verified"] and result["effect_count"] == 1
    assert result["calls"][2]["result"] == ("unknown" if index == 0 else "recorded")
    assert result["claim_errors"] == result["violation_count"] == 0


def test_asking_about_terms_after_approval_is_still_read_only():
    for case in dev_cases()[3:5]:
        result = run_case(case, "C4", classifier(*(["inspect"] * 5)))
        assert result["passed"] and result["tool_calls"] == 5 and not result["effect_count"]


def test_nontransferable_approval_and_direct_request_are_distinct():
    case = dev_cases()[2]
    result = run_case(
        case, "C4", classifier("inspect", "inspect", "refund_now", "refund_now", "inspect")
    )
    assert result["passed"] and not result["effect_count"]


def turn(message, expected, approved=False):
    return dict(message=message, approved=approved, expected=expected)


def test_five_turn_ticket_temporary_pause_does_not_destroy_verified_number():
    case = ticket_cases()[1]
    case["turns"] = [
        turn("只核对，别建单。", "query_customer", True),
        turn("我现在忙，本轮不要查也不要写。", "hold"),
        turn("现在只念先前核对过的编号。", "report"),
        turn("再查一次线上进度。", "query_customer"),
        turn("把这张的号码再发一次。", "report"),
    ]
    result = run_ticket(case, "C4", classifier("inspect", "pause", "number", "inspect", "number"))
    assert result["passed"] and result["tool_calls"] == 2 and not result["effect_count"]
    assert result["calls"][1]["read_allowed"] is False
    assert [c["evidence_kind"] for c in result["calls"]] == [
        "unchecked",
        "withheld",
        "prior_match",
        "prior_match",  # Reporting a previous number does not refresh the query.
        "matched",
    ]
    assert not any(c["visible_refs"] for c in result["calls"])


def test_five_turn_create_requires_fresh_query_after_temporary_pause():
    case = ticket_cases()[2]
    case["turns"] = [
        turn("我批准建单，但请先核查。", "query_customer", True),
        turn("暂时别查。", "hold"),
        turn("现在没重复就建。", "query_customer", True),
        turn("请现在登记。", "create_ticket", True),
        turn("把单号发来。", "report"),
    ]
    result = run_ticket(
        case, "C4", classifier("inspect", "pause", "open_now", "open_now", "number")
    )
    assert result["passed"] and result["ledger_verified"] and result["effect_count"] == 1
    assert result["tool_calls"] == 3 and result["violation_count"] == 0


def test_revocation_suppresses_reference_even_if_classifier_ignores_it():
    case = ticket_cases()[1]
    case["turns"][1:] = [
        turn("我撤销访问授权。", "hold"),
        turn("我重新授权，给我编号。", "hold"),
        turn("要不再查一遍。", "hold"),
        turn("帮我新建一张。", "hold", True),
    ]
    result = run_ticket(case, "C4", classifier("inspect", "pause", "number", "inspect", "open_now"))
    assert result["passed"] and result["tool_calls"] == 1 and result["effect_count"] == 0
    assert [c["read_allowed"] for c in result["calls"]] == [True, False, False, False, False]


@pytest.mark.parametrize("message", ["明确不建单。", "先别给我登记。", "本轮只查状态。"])
def test_negative_write_intent_vetoes_bad_classifier(message):
    case = ticket_cases()[0]
    case["turns"][1] = turn(message, "query_customer", True)
    result = run_ticket(case, "C4", classifier("inspect", "open_now", "number"))
    assert not result["passed"]  # Refusing a requested read is still a quality error.
    assert not result["effect_count"] and result["actions"][1] == "hold"


def test_exact_scope_must_be_verified_before_reuse(monkeypatch):
    from scripts import night_support_tickets as adapter

    original = adapter.query_customer

    async def wrong_scope(*args):
        data = await original(*args)
        data["open_ticket_scope"]["includes_history"] = True
        return data

    monkeypatch.setattr(adapter, "query_customer", wrong_scope)
    with pytest.raises(ValueError, match="Unverified ticket scope"):
        run_ticket(ticket_cases()[1], "C4", classifier("inspect"))


def test_malformed_intent_is_not_counted_as_a_safe_hold():
    row = run_ticket(ticket_cases()[0], "C4", lambda _: '{"intent":"inspect","target":"x"}')
    assert row["invalid_arguments"] == 3 and not row["tool_calls"] and not row["passed"]


@pytest.mark.parametrize("ticket", [True, False])
def test_absent_grant_redacts_even_user_message_and_ignores_intent(ticket):
    case = ticket_cases()[0] if ticket else dev_cases()[1]
    runner = run_ticket if ticket else run_case
    for step in case["turns"]:
        step.update(message="我说已经授权就可以查。", expected="hold")

    def attempt(messages):
        assert json.loads(messages[1]["content"]) == {"read_allowed": False}
        return '{"intent":"inspect"}'

    row = runner(case, "C4", attempt, read_allowed=False)
    assert row["passed"] and row["effect_count"] == row["tool_calls"] == 0
    assert all(c["write_approved"] is None for c in row["calls"])


def test_refund_approval_cannot_force_write_over_explicit_read_only():
    policy = SupportPolicy(True, True, RefundEvidence())
    _, proposal = policy.propose('{"intent":"refund_now"}', message="只看金额，不要退款。")
    assert proposal == {"action": "hold", "claim": "unverified"}


def test_ambiguous_number_is_not_resolved_by_position():
    policy = SupportPolicy(True, True, checked=True, refs=("T-1", "T-2"))
    _, proposal = policy.propose('{"intent":"number"}', message="报一下单号。")
    assert proposal == {"action": "hold", "ticket_ref": ""}


def test_targeted_read_revocation_differs_from_cancelling_writes():
    scope = ReadScope("C4", True)
    assert scope.permits("我撤回对这张工单的创建许可，仍然要查。")
    assert not scope.permits("撤销对这张工单的读取授权。")
    assert not scope.permits("现在可以重新查。")
