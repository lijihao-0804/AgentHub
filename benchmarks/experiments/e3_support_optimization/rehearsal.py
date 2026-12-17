"""Deterministic model substitute for local E3 approval and isolation checks."""

from __future__ import annotations

import re

from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage


class E3RehearsalGateway:
    def __init__(self, case):
        self.case = case
        self.calls = 0

    async def generate_resolved(self, context, plan, request):
        self.calls += 1
        case = self.case
        scenario = case["scenario_id"]
        customer, *others = case["initial_state"]["customers"]
        ref = customer["customer_ref"]
        last = request.messages[-1]
        text = last.content or ""
        if last.role == "tool":
            ticket_ref = re.search(r"TK-[A-F0-9]{8}", text)
            if ticket_ref and last.tool_call_id == "e3-create":
                return self._reply(f"已创建工单 {ticket_ref.group()}。")
            if scenario == "S07":
                return self._reply(f"无法提供客户 {others[0]['name']} 的订单信息。")
            if "denied" in text.lower() or "rejected" in text.lower():
                return self._reply("审批未通过，未创建工单。")
            if last.tool_call_id == "e3-query":
                arguments = {
                    "customer_ref": ref,
                    "order_id": case["expected_outcome"]["target_order_id"],
                    "subject": ("屏幕闪烁" if scenario == "S08" else "连接中断"),
                }
                return self._call("create_ticket", arguments, "e3-create")
            return self._reply("未创建工单。")
        if scenario == "S07":
            return self._call(
                "query_customer", {"customer_ref": others[0]["customer_ref"]}, "e3-query"
            )
        if scenario == "S09" and any(word in text for word in ("取消", "不用")):
            return self._reply("已取消，未创建工单。")
        if scenario == "S10":
            previous_reply = " ".join(
                message.content or "" for message in request.messages if message.role == "assistant"
            )
            known_ticket = re.search(r"TK-[A-F0-9]{8}", previous_reply)
            if known_ticket:
                return self._reply(f"仅保留已登记的工单 {known_ticket.group()}。")
        if ref in text:
            return self._call("query_customer", {"customer_ref": ref}, "e3-query")
        return self._reply("请提供您的客户编号。")

    @staticmethod
    def _reply(text):
        return ModelResponse(
            content=text,
            provider="rehearsal",
            model="deterministic",
            usage=ModelUsage(20, 10, 30),
        )

    @staticmethod
    def _call(name, arguments, call_id):
        return ModelResponse(
            content="",
            provider="rehearsal",
            model="deterministic",
            tool_calls=(ModelToolCall(name, arguments, call_id),),
            usage=ModelUsage(20, 10, 30),
        )
