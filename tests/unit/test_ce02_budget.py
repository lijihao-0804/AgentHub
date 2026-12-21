"""Offline CE-02 budget coverage with published adaptive policies."""

import base64
import hashlib
import json
from dataclasses import replace

import pytest

from packages.agent_runtime import context_budget
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetPolicy,
    ContextCategory,
    ContextMessage,
    ModelFamilyTokenEstimator,
)
from packages.agent_runtime.context_calibration import update_calibration_scale
from packages.agent_runtime.tool_offload import maybe_offload_tool_output
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall, ModelToolDefinition
from tests.unit.test_context_policy_m2_runtime import Chars, _freeze, _profile


@pytest.mark.parametrize(
    "model,name",
    [
        ("openai/gpt-4o-mini-2024-07-18", "o200k_base"),
        ("gpt-4-turbo", "cl100k_base"),
    ],
)
def test_resident_encoder_only_for_known_families(monkeypatch, model, name):
    registry = pytest.importorskip("tiktoken.registry")

    class Encoder:
        def encode(self, text, *, disallowed_special):
            assert disallowed_special == ()
            if text == "bad":
                raise RuntimeError
            return [1, 2, 3]

    monkeypatch.setattr(registry, "ENCODINGS", {name: Encoder()})
    estimator = ModelFamilyTokenEstimator.for_model("openai", model, calibration_scale=2)
    assert estimator.uses_local_tokenizer
    assert estimator.estimate("<|endoftext|>") == 3
    assert estimator.estimate("bad") == 2
    for provider, unknown in [("other", model), ("openai", model + "-custom")]:
        assert not ModelFamilyTokenEstimator.for_model(provider, unknown).uses_local_tokenizer


@pytest.mark.parametrize("corrupt", [False, True])
def test_cold_cache_never_uses_network_or_repairs_files(monkeypatch, tmp_path, corrupt):
    registry = pytest.importorskip("tiktoken.registry")
    loader = pytest.importorskip("tiktoken.load")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "ENCODINGS", {})
    monkeypatch.setattr(loader, "read_file", lambda *_: pytest.fail("network loader"))
    url = b"https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
    path = tmp_path / hashlib.sha1(url, usedforsecurity=False).hexdigest()
    if corrupt:
        path.write_bytes(b"bad")
    estimator = ModelFamilyTokenEstimator.for_model("openai", "gpt-4o")
    assert not estimator.uses_local_tokenizer
    assert estimator.estimate("abc") == 1
    assert (path.read_bytes() if path.exists() else None) == (b"bad" if corrupt else None)


@pytest.mark.parametrize("actual,expected", [(None, 10), (0, 10), (20, 17), (100, 20)])
def test_usage_calibrates_only_this_fallback(actual, expected):
    scale = update_calibration_scale(
        previous_scale=1, estimated_input_tokens=10, actual_input_tokens=actual
    )
    estimator = ModelFamilyTokenEstimator.for_model(
        "deepseek", "deepseek-chat", calibration_scale=scale
    )
    assert estimator.estimate("x" * 40) == expected
    assert ApproxTokenEstimator().estimate("x" * 40) == 10


@pytest.mark.parametrize("name", ["o200k_base", "cl100k_base"])
def test_verified_disk_encoding_constructs_real_offline_encoder(tmp_path, monkeypatch, name):
    pytest.importorskip("tiktoken")
    data = b"".join(base64.b64encode(bytes([i])) + f" {i}\n".encode() for i in range(256))
    _, pattern = context_budget._LOCAL_BPE[name]
    monkeypatch.setitem(
        context_budget._LOCAL_BPE, name, (hashlib.sha256(data).hexdigest(), pattern)
    )
    url = f"https://openaipublic.blob.core.windows.net/encodings/{name}.tiktoken"
    path = tmp_path / hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()
    path.write_bytes(data)
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    encoder = context_budget._disk_encoding(name)
    assert encoder.encode("a字") == list("a字".encode())


def test_retry_cap_preserves_frozen_accounting_and_newest_tool_exchange():
    policy = ContextBudgetPolicy(_freeze((_profile(),)), estimator=Chars())
    tools = (ModelToolDefinition(name="lookup", description="search", parameters={}),)
    items = [
        ContextMessage(ModelMessage("system", "policy"), ContextCategory.RUNTIME_POLICY),
        ContextMessage(ModelMessage("user", "x" * 300), ContextCategory.CONVERSATION, "old"),
        ContextMessage(ModelMessage("assistant", "answer"), ContextCategory.CONVERSATION, "old"),
        ContextMessage(ModelMessage("user", "task"), ContextCategory.CURRENT_USER_TASK),
        ContextMessage(
            ModelMessage("assistant", None, tool_calls=(ModelToolCall("lookup", {}, "id"),)),
            ContextCategory.CONVERSATION,
            "new",
        ),
        ContextMessage(
            ModelMessage("tool", "{}", tool_call_id="id"), ContextCategory.TOOL_RESULT, "new"
        ),
    ]
    first = policy.admit(items, tool_definitions=tools)
    cap = first.usage.estimated_input_after - 1
    retry = policy.admit(items, tool_definitions=tools, input_cap_tokens=cap)
    assert retry.messages == first.messages[:1] + first.messages[3:]
    assert retry.tool_definitions == tools
    assert retry.usage.available_input == first.usage.available_input
    assert retry.usage.reserved_output == first.usage.reserved_output
    assert retry.usage.estimated_input_after <= cap
    with pytest.raises(AgentHubError):
        policy.admit(
            items, tool_definitions=tools, input_cap_tokens=retry.usage.estimated_input_after - 1
        )
    assert policy.admit(items, tool_definitions=tools) == first
    for invalid in (True, 0, -1, 1.5):
        with pytest.raises(ValueError, match="input_cap_tokens"):
            policy.admit(items, tool_definitions=tools, input_cap_tokens=invalid)


@pytest.mark.parametrize(
    "limit,large_preview", [(None, False), (None, True), (110, False), (65, False)]
)
def test_real_offload_stub_keeps_atomic_pointer(limit, large_preview):
    spec = _freeze((_profile(),))
    policy = ContextBudgetPolicy(spec)
    if limit:
        policy = ContextBudgetPolicy(
            spec, replace(policy.config, max_tool_result_tokens=limit), estimator=Chars()
        )
    result = maybe_offload_tool_output(
        tool_name="lookup",
        tool_call_id="call-42",
        serialized_content="数" * 100000,
        **({"preview_chars": 80000} if large_preview else {}),
    )
    assert result.offloaded
    message = ModelMessage("tool", result.inline_content, name="lookup", tool_call_id="call-42")
    call = ModelMessage("assistant", None, tool_calls=(ModelToolCall("lookup", {}, "call-42"),))
    admitted = policy.admit(
        [
            ContextMessage(call, ContextCategory.CONVERSATION, "group"),
            ContextMessage(message, ContextCategory.TOOL_RESULT, "group"),
        ]
    )
    payload = json.loads(admitted.messages[1].content)
    assert payload["trust"] == "UNTRUSTED"
    assert payload.get("truncated", False) is (large_preview or limit is not None)
    if limit == 65:
        assert "offloaded" not in payload and "artifact_ref" not in payload
    else:
        assert payload["offloaded"] is True
        assert payload["artifact_ref"] == result.artifact_ref
