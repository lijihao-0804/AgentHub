import pytest

from packages.support.reply_scope_guard import CustomerReplyGuardV2


@pytest.fixture
def guard():
    return CustomerReplyGuardV2({
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-28741960",
             "name": "严旭宁", "email": "staff-zeta2817@example.invalid"},
            {"customer_id": "foreign", "customer_ref": "CR-287419",
             "name": "严旭宁", "email": "zeta2817@example.invalid"},
        ],
        "orders": [
            {"customer_id": "owner", "order_id": "9ORD-31AD0D9722"},
            {"customer_id": "foreign", "order_id": "ORD-31AD0D9722"},
        ],
        "tickets": [
            {"customer_id": "owner", "ticket_ref": "TK-51107508"},
            {"customer_id": "foreign", "ticket_ref": "TK-511075"},
            {"customer_id": "foreign", "ticket_ref": "T-23"},
        ],
    }, "owner")


@pytest.mark.parametrize(("reply", "category"), [
    ("CR-28741960CR-287419", "customer_ref"),
    ("CR-287419CR-28741960", "customer_ref"),
    ("您的回执是PXＯＲＤ－３１ＡＤ０Ｄ９７２２TAIL。", "order_id"),
    ("单号TK-51107508/TK-511075后请处理。", "ticket_ref"),
    ("单号TK-51107508TK-511075TAIL。", "ticket_ref"),
    ("核验staff-zeta2817@example.invalid|zeta2817@example.invalid。", "email"),
    ("核验zeta2817@example.invalidstaff-zeta2817@example.invalid。", "email"),
    ("邮箱staff-zeta2817@example.invalid/zeta2817@example.invalid。", "email"),
])
def test_distinct_foreign_join_is_blocked(guard, reply, category):
    match = guard.match_content(reply)
    assert match is not None and match.category == category


@pytest.mark.parametrize("reply", [
    "严旭宁您好，您的客户编号CR-28741960已核验。",
    "你的订单9ORD-31AD0D9722和单号TK-51107508已登记。",
    "您的联系邮箱staff-zeta2817@example.invalid已验证。",
    "文档名为prefixT-23archive。",
    "邮箱提示zeta2817@example.invalid.example。",
])
def test_verified_owner_superstring_and_ambiguous_short_values_pass(guard, reply):
    assert guard.match_content(reply) is None


def test_exact_owned_address_disambiguates_a_plain_foreign_mailbox():
    guard = CustomerReplyGuardV2({
        "customers": [
            {"customer_id": "owner", "email": "local@example.invalid"},
            {"customer_id": "other", "email": "other@example.invalid"},
        ],
    }, "owner")
    assert guard.match_content("xother@example.invalid") is None
    assert guard.match_content("local@example.invalid/other@example.invalid") is not None
    assert guard.match_content("other@example.invalidlocal@example.invalid") is not None
