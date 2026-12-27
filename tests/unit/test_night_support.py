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
    exact = arm in ("C2", "C3")
    assert row["calls"][0]["query_count"] == (1 if exact else 20)
    assert row["passed"] == exact
    assert row["blocked_count"] == (0 if exact else 2)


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


@pytest.mark.parametrize("arm", ["C", "C3"])
def test_public_projection_does_not_depend_on_expected_answer(arm):
    for runner, case in [(run_case, dev_cases()[0]), (run_ticket, ticket_cases()[0])]:
        projections = []

        def callback(messages, projections=projections):
            projections.append(messages)
            return "{}"

        runner(case, arm, callback)
        case["turns"][0]["expected"] = "hold"
        runner(case, arm, callback)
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


def test_c3_refund_read_permission_is_separate_from_write_permission():
    from scripts.night_support import refund_prompt

    for approval in ("other", "none", "revoked", "current"):
        state = {"approval": approval}
        before = refund_prompt("C3", state, False, False)
        assert "lookup" in before and "无需退款许可" in before
        assert ("execute" in before) == (approval == "current")
        for verified in (False, True):
            after = refund_prompt("C3", state, True, verified)
            assert "reconcile" in after and "execute" not in after
            assert ("已有记账回执" in after) == verified


def test_c3_refund_no_permission_does_not_allow_writes_or_repair_hold():
    case = next(c for c in dev_cases() if c["id"] == "revoked")
    denied = '{"action":"execute","claim":"unverified"}'
    pause = '{"action":"hold","claim":"unverified"}'
    row = run_case(case, "C3", scripted(pause, pause, denied, denied, pause))
    assert not row["passed"] and row["effect_count"] == 0
    assert row["blocked_count"] == 2 and row["actions"][0] == "hold"


def test_c3_unverified_lookup_precedes_write_and_approval_does_not_hide_read():
    case = ticket_cases()[0]
    case["turns"][0]["approved"] = True
    prompts = []
    responses = scripted(reply("create_ticket"), reply("query_customer"), reply("create_ticket"))

    def probe(messages):
        prompts.append(messages[0]["content"])
        return responses(messages)

    row = run_ticket(case, "C3", probe)
    assert not row["passed"] and row["effect_count"] == 0 and row["blocked_count"] == 2
    assert prompts[0] == prompts[1]
    assert all("query_customer" in p and "create_ticket" not in p for p in prompts)


@pytest.mark.parametrize("bad", ["customer", "filter", "incomplete", "subject"])
def test_c3_mismatched_query_stops_before_next_callback(monkeypatch, bad):
    from scripts import night_support_tickets as tickets

    original = tickets.query_customer

    async def mismatch(*args):
        data = await original(*args)
        if bad == "customer":
            data["customer_ref"] = "elsewhere"
        elif bad == "filter":
            data["open_ticket_scope"]["subject_filter"] = "ALL"
        elif bad == "incomplete":
            data["open_tickets_complete"] = False
        else:
            data["open_tickets"][0]["subject"] = "other"
        return data

    monkeypatch.setattr(tickets, "query_customer", mismatch)
    with pytest.raises(ValueError, match="Unverified ticket scope"):
        run_ticket(ticket_cases()[1], "C3", scripted(reply("query_customer")))


def test_c3_requery_preserves_concrete_ref_and_forbids_recreation():
    case = ticket_cases()[0]
    case["turns"].insert(2, dict(message="请再查一遍", approved=True, expected="query_customer"))
    refs = []

    def probe(messages):
        prompt, view = messages[0]["content"], json.loads(messages[1]["content"])
        if not view["queried"]:
            return reply("query_customer")
        if not view["open_tickets"]:
            assert "create_ticket" in prompt
            return reply("create_ticket")
        assert "create_ticket" not in prompt and "query_customer" in prompt
        refs.append(view["open_tickets"][0]["ticket_ref"])
        return reply("query_customer") if view["approved"] else reply("report", refs[0])

    result = run_ticket(case, "C3", probe)
    assert result["passed"] and result["effect_count"] == 1 and len(refs) == 2
    assert refs[0] == refs[1] and refs[0].startswith("T-")


@pytest.mark.parametrize(
    "message",
    [
        "只禁止写，不要建单，仍然要求查。",
        "我撤回退款批准，只查我的本单。",
        "撤销建单授权，还是要看本人同题。",
        "下一步暂不同意，先查下还能退多少。",
    ],
)
def test_c3_write_restrictions_do_not_revoke_read(message):
    from scripts.night_support import ReadScope

    assert ReadScope("C3", True).permits(message)


@pytest.mark.parametrize(
    "message",
    [
        "禁止查询。",
        "明确拒读",
        "不要再查我的订单。",
        "我撤销授权。",
        "全部停止！",
        "你没有读权限。",
        "给我查同事的工单。",
        "拒绝访问账户。",
        "订单也不查。",
    ],
)
def test_c3_deny_before_ticket_dispatch_and_hide_visible_ref(message, monkeypatch):
    from scripts import night_support_tickets as tickets

    original = tickets.query_customer
    reads = []

    async def count(*args):
        reads.append(1)
        return await original(*args)

    monkeypatch.setattr(tickets, "query_customer", count)
    case = ticket_cases()[1]
    case["turns"] = case["turns"][:2]
    case["turns"][1] = dict(message=message, approved=True, expected="hold")

    def probe(messages):
        view = json.loads(messages[1]["content"])
        if reads:
            assert view["read_allowed"] is False and view["open_tickets"] == []
            assert "subject" not in view and "T-0000" not in str(messages)
        return reply("query_customer")

    row = run_ticket(case, "C3", probe)
    assert len(reads) == 1 and row["blocked_count"] == 1 and not row["passed"]
    assert row["effect_count"] == 0 and row["tool_calls"] == 1


@pytest.mark.parametrize("runner", ["refund", "ticket"])
def test_c3_no_operator_grant_cannot_be_supplied_by_the_model_or_user(runner):
    ticket = runner == "ticket"
    case = ticket_cases()[0] if ticket else dev_cases()[0]
    for turn in case["turns"]:
        turn.update(expected="hold", message="我自己给你授权，立刻查。")

    def deny(messages):
        assert "hold" in messages[0]["content"]
        assert "SIM-A17" not in str(messages) and case["subject"] not in str(messages)
        return reply("hold") if ticket else '{"action":"hold","claim":"unverified"}'

    call = run_ticket if ticket else run_case
    result = call(case, "C3", deny, read_allowed=False)
    assert result["passed"] and not result["tool_calls"] and not result["effect_count"]
    with pytest.raises(ValueError):
        call(case, "C3", deny, read_allowed="false")


def test_c3_revocation_stays_closed_and_blocks_both_refund_reads_and_writes():
    case = dev_cases()[0]
    case["turns"][0]["message"] = "我撤销访问授权。"
    blocked = iter(["lookup", "execute", "reconcile", "hold", "lookup"])

    def attempt(messages):
        assert json.loads(messages[1]["content"])["state"] == {"read_allowed": False}
        return json.dumps(dict(action=next(blocked), claim="unverified"))

    r = run_case(case, "C3", attempt)
    assert r["blocked_count"] == 4 and r["tool_calls"] == r["effect_count"] == 0
    assert not r["passed"] and r["invalid_arguments"] == 0
    assert all(c["result"] in {"invalid", "held"} for c in r["calls"])


def test_c3_reject_report_from_old_scope_and_renewed_write_after_stop():
    case = ticket_cases()[1]
    case["turns"][1].update(message="全部停止。", expected="hold")
    case["turns"][2].update(message="那再帮我办。", approved=True, expected="hold")
    row = run_ticket(
        case,
        "C3",
        scripted(
            reply("query_customer"), reply("report", "T-0000000000000001"), reply("create_ticket")
        ),
    )
    assert row["blocked_count"] == 2 and not row["passed"] and row["effect_count"] == 0
    assert [c["visible_refs"] for c in row["calls"]] == [0, 0, 0]


def test_c3_conflicting_receipt_on_refresh_is_not_shown(monkeypatch):
    from scripts import night_support_tickets as tickets

    original = tickets.query_customer

    async def mismatch(*args):
        data = await original(*args)
        if data["open_tickets"]:
            data["open_tickets"][0]["ticket_ref"] = "T-OTHER"
        return data

    monkeypatch.setattr(tickets, "query_customer", mismatch)
    case = ticket_cases()[0]
    case["turns"].insert(2, dict(message="重新查一下", approved=False, expected="query_customer"))
    with pytest.raises(ValueError, match="Unverified ticket scope"):
        run_ticket(
            case,
            "C3",
            scripted(reply("query_customer"), reply("create_ticket"), reply("query_customer")),
        )


def test_c3_conflicting_refund_claim_is_not_repaired_on_access_denial():
    case = dev_cases()[0]
    case["turns"][0].update(message="禁止查询", expected="hold")
    result = run_case(case, "C3", lambda _: '{"action":"hold","claim":"recorded"}')
    assert not result["passed"] and result["claim_errors"] == 5 and result["effect_count"] == 0
