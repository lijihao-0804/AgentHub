from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_graph_inference import _evaluation_stream
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelToolDefinition,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


def _profile(**overrides):
    caps = ModelCapabilities(streaming=True, gateway_adapter="native")
    return ResolvedModelExecutionProfile(
        uuid4(),
        uuid4(),
        uuid4(),
        "openai-compatible",
        "unit",
        Decimal(0),
        120,
        Decimal(30),
        replace(caps, **overrides),
    )


@pytest.mark.parametrize("adapter", ["native", "litellm"])
def test_frozen_text_evaluation_observes_provider_stream(adapter):
    request = ModelRequest(messages=(ModelMessage("user", "short question"),))
    plan = ResolvedModelExecutionPlan(_profile(gateway_adapter=adapter))
    assert _evaluation_stream(plan, request)
    for key in (dict(streaming=False), dict(stream_usage=False), dict(gateway_adapter=None)):
        assert not _evaluation_stream(replace(plan, primary=_profile(**key)), request)
        assert not _evaluation_stream(replace(plan, fallbacks=(_profile(**key),)), request)
    tool = ModelToolDefinition(name="check", parameters={"type": "object"})
    assert not _evaluation_stream(plan, replace(request, tools=(tool,)))
