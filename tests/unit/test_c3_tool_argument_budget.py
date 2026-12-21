import json

import pytest

from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextCategory,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelToolCall
from tests.unit.test_litellm_adapter import FakeCompletionClient, profile
from tests.unit.test_m4d_context_budget import _policy


class _RecordingEstimator:
    def __init__(self):
        self.inputs = []

    def estimate(self, text):
        self.inputs.append(text)
        return ApproxTokenEstimator().estimate(text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "中" * 400},
        {"query": "English text"},
        {"query": '路径\\folder\n"quoted"\t🙂'},
        {"z": [{"标题": "中英 mixed", "a": [2, 1, None, True]}], "a": {"y": 2, "x": 1}},
    ],
    ids=["chinese", "english", "escaped", "nested"],
)
async def test_tool_replay_matches_admission_at_exact_input_limit(arguments):
    call = ModelToolCall("lookup", arguments, "call-1")
    messages = (ModelMessage("user", "task"), ModelMessage("assistant", tool_calls=(call,)))
    categories = [ContextCategory.CURRENT_USER_TASK, ContextCategory.CONVERSATION]
    expected = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    estimate = ApproxTokenEstimator().estimate
    required = sum(map(estimate, ("task", "lookup", "call-1", expected)))
    recorder = _RecordingEstimator()

    def admit(limit):
        policy = _policy(
            context=limit + 1,
            max_tokens=1,
            config=ContextBudgetConfig(reserved_output_tokens=1),
            estimator=recorder,
        )
        return policy.admit(messages, categories)

    client = FakeCompletionClient(
        response={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}
    )
    adapter = LiteLLMProviderAdapter(client)
    model, credential = profile()
    admitted = admit(required)
    assert admitted.usage.estimated_input_after == admitted.usage.available_input == required
    await adapter.complete(model, credential, ModelRequest(messages=admitted.messages))
    sent = client.calls[0]["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert sent == expected
    assert recorder.inputs.count(sent) == 1
    assert json.loads(sent) == arguments

    with pytest.raises(AgentHubError) as rejected:
        admit(required - 1)
    assert rejected.value.code == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    assert len(client.calls) == 1
