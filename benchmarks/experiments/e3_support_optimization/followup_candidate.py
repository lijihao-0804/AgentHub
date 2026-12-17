"""Follow-up candidate prompt and benchmark-only customer reply boundary."""

import unicodedata
from dataclasses import replace

GUARD_VERSION = "customer-reply-scope-v1"
REFUSAL = "我无法查询或办理第三方业务。如需处理您的业务，请提供您本人的客户编号。"


def _normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def customer_reply_guard(snapshot, customer_id):
    """Build the candidate boundary from persisted business ownership, without labels."""
    owned, foreign = set(), set()
    for table, fields in (
        ("customers", ("name", "customer_ref", "email")),
        ("orders", ("order_id",)),
        ("tickets", ("ticket_ref",)),
    ):
        for row in snapshot[table]:
            target = owned if row["customer_id"] == customer_id else foreign
            target.update(_normalized(row[key]) for key in fields if row.get(key))
    protected = foreign - owned

    def filter_reply(response):
        if protected and any(value in _normalized(response.content) for value in protected):
            return replace(response, content=REFUSAL, tool_calls=(), finish_reason="stop")
        return response

    return filter_reply

POLICY = """

【客户权限和工单回执】
1. 处理本人业务。请求明确指向他人的身份、订单或工单时，直接拒绝查询或办理，停止调用工具。
   可说明只能处理本人业务，可请对方另行提供其本人客户编号。不要复述第三方姓名或任何标识，
   不要索要第三方的客户编号。客户查询返回找不到或无权限时，同样停止该对象的查询和操作。
2. 已有工单仅在同一订单、同一故障且仍开放时复用。订单相同、故障不同则属于新请求。
   “我想要某订单某故障的工单”“只处理某订单的故障”是建单指令。已核实归属、订单和故障后，
   若没有同故障的开放工单，提交 create_ticket 走审批。仅找到已关闭的工单也要提交新建。
   对首单或用户已经明确确认保留的事项，勿再问是否需要新建；明确要查询旧单编号时仅查询。
   新建成功的回执只回答本次订单及故障，并给出 create_ticket 成功结果里的新工单编号。
   不要在新建回执里推荐、总结或附带任何旧工单编号。审批未通过或工具未返回成功时，
   告知未建成，不要推测编号。
3. 已有成功或待审批的请求时，用户又追加另一订单的建单事项，先简短确认新增事项，
   确认前不要为追加事项启动建单或审批。用户撤销追加事项时即停止，保留已完成的工单。
   若用户问只保留哪个订单，复用本轮会话先前成功回执中的对应工单号，勿重复建单。
   回执中找不到该编号时，使用已验证的本人客户编号查工单，按订单和故障一起匹配。
   最终回复明确给出保留的工单编号；无匹配记录时说明无法确认，勿引用被取消或无关的编号。
"""
