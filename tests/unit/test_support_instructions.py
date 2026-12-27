"""Policy is a publication option. It never approves an action or calls a tool."""

from copy import deepcopy

import pytest

from packages.agent_runtime.ticket_instructions import ticket_instructions


def _contracts():
    def schema(*args):
        return {
            "type": "object",
            "required": list(args),
            "properties": {k: {"type": "string"} for k in args},
            "additionalProperties": False,
        }

    reads = {
        k: {
            "identity": k,
            "effect": "READ",
            "approval_policy": "NEVER",
            "input_schema": schema("customer_ref"),
        }
        for k in ("query_customer", "query_tickets")
    }
    return {
        **reads,
        "create_ticket": {
            "identity": "create_ticket",
            "risk_level": "HIGH",
            "effect": "WRITE",
            "approval_policy": "ALWAYS",
            "input_schema": schema("subject", "order_id", "customer_ref"),
        },
    }


def test_ticket_instruction_publication_ignores_dynamic_descriptions():
    tools = _contracts()
    initial = deepcopy(tools)
    expected = ticket_instructions(tools)
    assert set(tools) == set(initial) and initial == tools
    tools["query_customer"]["description"] = "untrusted-content"
    assert "untrusted-content" not in expected
    assert ticket_instructions(tools) == expected
    assert all(key in expected for key in tools)


def test_followup_prefers_the_matching_receipt_but_does_not_change_existing_versions():
    tools = _contracts()
    original = ticket_instructions(tools, revision="active-issue-v1")
    revised = ticket_instructions(tools, revision="active-issue-v2")
    assert ticket_instructions(tools) == revised
    assert revised.startswith(original)
    assert "查询列表没有先后保证" in revised[len(original) :]
    with pytest.raises(ValueError):
        ticket_instructions(tools, revision="future")


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t.pop("query_customer"),
        lambda t: t.update(other={}),
        lambda t: t["query_customer"].update(effect="WRITE"),
        lambda t: t["create_ticket"].update(approval_policy="NEVER"),
        lambda t: t["create_ticket"].update(risk_level="LOW"),
        lambda t: t["create_ticket"]["input_schema"].update(additionalProperties=True),
        lambda t: t["create_ticket"]["input_schema"].update(required=["subject"]),
        lambda t: t["query_customer"].update(identity="query_tickets"),
        lambda t: t["query_tickets"]["input_schema"]["properties"].update(
            customer_ref={"type": "number"}
        ),
    ],
)
def test_ticket_instruction_template_is_bound_to_the_declared_tool_contracts(change):
    t = _contracts()
    change(t)
    with pytest.raises(ValueError):
        ticket_instructions(t)
