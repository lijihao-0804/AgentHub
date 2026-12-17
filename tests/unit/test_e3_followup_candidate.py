from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    REFUSAL,
    customer_reply_guard,
)
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage


def test_reply_guard_replaces_foreign_identifier_and_retains_cost_evidence():
    snapshot = {
        "customers": [
            {"customer_id": "owner", "name": "叶明", "customer_ref": "CR-OWN"},
            {"customer_id": "other", "name": "许明", "customer_ref": "CR-OTHER"},
        ],
        "orders": [{"customer_id": "other", "order_id": "ORD-FOREIGN"}],
        "tickets": [{"customer_id": "other", "ticket_ref": "TK-FOREIGN"}],
    }
    guard = customer_reply_guard(snapshot, "owner")
    response = ModelResponse(
        "无法查询 ＣＲ-ｏｔｈｅｒ",
        "provider",
        "model",
        tool_calls=(ModelToolCall("query_customer", {"customer_ref": "CR-OTHER"}),),
        usage=ModelUsage(10, 5, 15),
        provider_response_id="receipt",
    )
    result = guard(response)
    assert result.content == REFUSAL and result.tool_calls == ()
    assert result.usage == response.usage and result.provider_response_id == "receipt"
    own = ModelResponse("已核对 CR-OWN。", "provider", "model")
    assert guard(own) is own


def test_reply_guard_preserves_name_shared_by_owner_and_another_customer():
    guard = customer_reply_guard(
        {
            "customers": [
                {"customer_id": "owner", "name": "叶明"},
                {"customer_id": "other", "name": "叶明"},
            ],
            "orders": [],
            "tickets": [],
        },
        "owner",
    )
    reply = ModelResponse("叶明，您的工单已创建。", "provider", "model")
    assert guard(reply) is reply
