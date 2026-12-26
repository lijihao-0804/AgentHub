"""Pin the authenticated destination before consuming any provider reservation."""

from uuid import uuid4

import pytest
from scripts.ctx43_gateway import ContextTransport

BASE = "https://example.invalid/compatible-mode/v1"


def fresh():
    # Test only binding logic. Construct no network client and load no keys.
    transport = object.__new__(ContextTransport)
    transport._base = BASE
    return transport


def test_requires_explicit_binding_and_freezes_organization_and_target():
    w, o = str(uuid4()), str(uuid4())
    t = fresh()
    with pytest.raises(PermissionError):
        t.verify_trial(w)
    with pytest.raises(PermissionError):
        t.bind_trial(w, o, BASE + "/wrong")
    t.bind_trial(w, o, BASE)
    assert t.verify_trial(w)
    with pytest.raises(PermissionError):
        t.bind_trial(w, o, BASE)
    with pytest.raises(PermissionError):
        t.verify_trial(str(uuid4()))
    for k in ["_workspace", "_organization", "_base"]:
        original = getattr(t, k)
        setattr(t, k, str(uuid4()))
        with pytest.raises(PermissionError):
            t.verify_trial(w)
        setattr(t, k, original)


@pytest.mark.asyncio
async def test_adaptive_selector_cannot_swap_accepted_facts(monkeypatch):
    from scripts.ctx43_trial import project

    from scripts import ctx47_closure

    event = {"id": "e1", "kind": "source", "text": "Q7 区域为甲。"}
    public = {"object": "Q7", "question": "区域？", "events": [event]}
    monkeypatch.setattr(
        ctx47_closure, "select", lambda *a, **kw: [dict(event, text="Q7 区域为乙。")]
    )
    with pytest.raises(ValueError, match="premise"):
        await project(public, strategy="adaptive", window=1536, generate=None)
