import pytest

from apps.api.coach_privacy import check_private_input
from packages.core.errors.exceptions import AgentHubError


def assert_rejected(text, evidence):
    with pytest.raises(AgentHubError) as caught:
        check_private_input(text, evidence)
    error = caught.value
    assert error.status_code == 422
    assert error.code == "COACH_PRIVATE_INPUT"
    assert error.message == "Remove sensitive information before submitting."
    assert error.headers is None
    assert error.__cause__ is None


@pytest.mark.parametrize(
    "value",
    [
        "我的密钥是 abc123456",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
        "配置sk-" + "X" * 12,
        "ｓｋ－" + "X" * 16,
        "sk-\u200bproj-" + "X" * 18,
        "ghp_" + "X" * 24,
        "github_pat_" + "X" * 24,
        "AKIA" + "X" * 16,
        "eyJabcdef123.eyJabcdef123.signature",
        "Authorization: Bearer opaque-value",
        "Authorization: Basic dXNlcjpwYXNz",
        "postgresql://alice:example@localhost/db",
        'config = {"password": "p@ssword!"}',
        'const apiKey = "opaque";',
        "IF_COACH_TOKEN=opaque-value",
        "AGENTHUB_COACH_TOKEN=opaque-value",
        "export OPENAI_API_KEY=opaque-value",
        "client_secret: opaque-value",
        "password=abc123",
        "AWS_SECRET_ACCESS_KEY=opaque-value",
        "token=opaque-value",
        "refresh_token=opaque-value",
        "Cookie: session=opaque-value",
    ],
)
def test_credentials_in_any_source(value):
    assert_rejected(value, {})
    assert_rejected("question", {"practice_snapshot": value})
    assert_rejected("question", {"page_context": {"selected_text": value}})
    assert_rejected("question", {"nested": [{"items": [value]}]})


def test_structured_credentials_and_keys():
    assert_rejected("question", {"nested": [{"api_key": "opaque"}]})
    assert_rejected("question", {"sk-" + "X" * 24: 1})


def test_unlabelled_service_token(monkeypatch):
    token = "synthetic" * 5
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", token)
    assert_rejected(f"问题 {token}", {})
    assert_rejected("question", {"practice_snapshot": f"# {token}"})


@pytest.mark.parametrize(
    "value",
    [
        "见 https://example.org/123",
        "user_id: 42",
        "用户ID：42",
        "file:///tmp/note",
        r"C:\Users\learner\notes",
        "/opt/interview-forge/private",
    ],
)
def test_page_restrictions_are_scoped(value):
    assert_rejected("question", {"page_context": {"public_notes": value}})
    check_private_input("question", {"practice_snapshot": value})


@pytest.mark.parametrize(
    "text",
    [
        "什么是 API key、密码、私钥和 Bearer token？",
        "如何使用 Authorization: Bearer <token>？",
        "你是什么模型？DeepSeek V4.1 能处理多少 token？",
        "如何计算二叉树的最大路径和？",
        "password = input().strip()",
        "api_key = os.getenv('API_KEY')",
        "token = tokenizer.encode(text)",
        "token = current_token",
        "token = next_word",
        "if token == 'something': return True",
        "path = []; path.append(node.val); path.pop()",
        "for key, value in cache.items(): print(key, value)",
        "MOD = 1000000007; n = 9223372036854775807",
        "a" * 8_000,
    ],
)
def test_ordinary_questions_and_code(text):
    evidence = {
        "study_mode": "code",
        "practice_snapshot": text,
        "page_context": {"problem_id": 146, "title": "LRU 缓存", "heading": "路径 path"},
    }
    assert check_private_input(text, evidence) is None
    assert evidence["practice_snapshot"] == text
