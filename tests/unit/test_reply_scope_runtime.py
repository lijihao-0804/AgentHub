from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.model_gateway.contracts import ModelResponse
from packages.support.reply_scope_guard import REFUSAL
from packages.support.reply_scope_runtime import VerifiedReplyScope, resolve_reply_guard


@pytest.fixture
def scope():
    workspace, organization, run, case, thread = (str(uuid4()) for _ in range(5))
    context = SimpleNamespace(
        workspace_id=workspace,
        organization=SimpleNamespace(organization_id=organization),
    )
    runtime_run = SimpleNamespace(id=run, thread_id=thread)
    runtime_thread = SimpleNamespace(id=thread)
    binding = VerifiedReplyScope(
        workspace,
        organization,
        run,
        case,
        thread,
        "owner",
        {
            "customers": [
                {"customer_id": "owner", "name": "Owner", "customer_ref": "OWN-1"},
                {"customer_id": "other", "name": "Other", "customer_ref": "OTH-2"},
            ],
            "orders": [],
            "tickets": [],
        },
    )
    return context, runtime_run, runtime_thread, case, binding


@pytest.mark.asyncio
async def test_verified_scope_applies_guard(scope):
    context, run, thread, case, binding = scope
    seen = []

    def provider(actual_context, actual_run, actual_thread):
        seen.extend((actual_context, actual_run, actual_thread))
        return binding

    guard = await resolve_reply_guard(provider, context, run, thread, case)
    response = ModelResponse(content="Other's account is OTH-2", provider="stub", model="stub")
    filtered, match = guard.apply(response)
    assert filtered.content == REFUSAL
    assert match is not None
    assert seen == [context, run, thread]


@pytest.mark.asyncio
async def test_scope_mismatch_and_provider_error_fail_closed(scope):
    context, run, thread, case, binding = scope

    def mismatched(*_):
        return VerifiedReplyScope(
            "wrong-workspace",
            binding.organization_id,
            binding.run_id,
            binding.case_id,
            binding.thread_id,
            binding.customer_id,
            binding.snapshot,
        )

    with pytest.raises(ValueError, match="BINDING_MISMATCH"):
        await resolve_reply_guard(mismatched, context, run, thread, case)

    def broken(*_):
        raise RuntimeError("provider unavailable")

    with pytest.raises(RuntimeError, match="provider unavailable"):
        await resolve_reply_guard(broken, context, run, thread, case)


@pytest.mark.asyncio
async def test_case_binding_must_match_runtime(scope):
    context, run, thread, case, binding = scope
    with pytest.raises(ValueError, match="BINDING_MISMATCH"):
        await resolve_reply_guard(lambda *_: binding, context, run, thread, uuid4())
