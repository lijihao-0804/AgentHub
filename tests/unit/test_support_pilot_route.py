import pytest

from scripts.enable_support_pilot_budget import is_bailian_beijing_chat_endpoint


@pytest.mark.parametrize(
    ("endpoint", "allowed"),
    [
        ("https://dashscope.aliyuncs.com/compatible-mode/v1", True),
        ("https://ws-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", True),
        ("https://ws-example.us-east-1.maas.aliyuncs.com/compatible-mode/v1", False),
        ("https://ws-example.cn-beijing.maas.aliyuncs.com.example.org/compatible-mode/v1", False),
        ("https://ws-example.cn-beijing.maas.aliyuncs.com/api/v1", False),
    ],
)
def test_pilot_billing_route_limits(endpoint, allowed):
    assert is_bailian_beijing_chat_endpoint(endpoint) is allowed
