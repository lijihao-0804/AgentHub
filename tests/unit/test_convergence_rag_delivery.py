import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.context.rag_delivery import delivery_observation
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_runtime_rag_evidence_projection import _identifiers, _record


def observe(
    *,
    answer="图鉴.册数=16卷 [R00001E1]",
    asked="图鉴.册数？",
    second="图鉴.定价=28元",
    denied=False,
    removed=False,
    drift=False,
):
    ws = uuid4()
    ctx = SimpleNamespace(
        workspace_id=str(ws),
        user_id=str(uuid4()),
        permissions={"tool_run"} if denied else {"knowledge_run", "tool_run"},
    )
    refs = [_identifiers(1), _identifiers(2)]
    run = SimpleNamespace(
        workspace_id=ws, id=uuid4(), effective_knowledge_snapshots=[] if drift else refs
    )
    plan = assemble_evidence_plan(
        [_record(1, "图鉴.册数=16卷"), _record(2, second)],
        refs,
        budget=4000,
        estimator=len,
        citation_prefix="R00001E",
    )
    user = ModelMessage("user", asked)
    messages = [user, ModelMessage("tool", json.dumps(plan.payload), "search_knowledge", "call")]
    request = SimpleNamespace(messages=[user] if removed else messages)
    before = {"messages": messages, "rag_evidence_registry": plan.registry}
    return delivery_observation(ctx, run, before, request, answer)


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({}, "supported"),
        ({"answer": "图鉴.册数=16元 [R00001E1]"}, "wrong_value"),
        ({"answer": "图鉴.册数=28元 [R00001E2]"}, "unbound"),
        ({"answer": "图鉴.册数=16卷 [R00099E9]"}, "unbound"),
        ({"second": "图鉴.册数=15卷"}, "missing"),
        ({"removed": True}, "missing"),
        ({"answer": "目录.册数=16卷 [R00001E1]"}, "not_parsed"),
        ({"answer": "未获确认"}, "not_parsed"),
    ],
)
def test_literal_projection_separates_failure_types(kwargs, field):
    raw = observe(**kwargs)
    assert raw["rag_delivery"][field] == 1
    assert _safe_step_metadata(raw) == raw
    assert "图鉴" not in json.dumps(raw, ensure_ascii=False)


def test_untrusted_metadata_or_foreign_binding_is_never_persisted():
    assert observe(denied=True) == observe(drift=True) == {}
    for update in (
        {"text": "private"},
        {"fields": True},
        {"format": "unknown"},
        {"delivered": 9999},
    ):
        payload = {**observe()["rag_delivery"], **update}
        assert _safe_step_metadata({"rag_delivery": payload}) == {}
    assert observe(asked="can you open demo.py")["rag_delivery"]["fields"] == 0
