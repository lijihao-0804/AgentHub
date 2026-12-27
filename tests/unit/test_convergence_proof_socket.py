"""Verify the real service-side voice stream admission, using synthetic sound."""

import time
from dataclasses import replace
from uuid import uuid4

from tests.unit.test_convergence_voice_grant import FRAME, TOKEN, _proof
from tests.unit.test_voice_interview_transport import (
    ERROR,
    EXAMPLE,
    OPEN,
    PCM,
    QUESTION,
    READY,
    _rejected,
    lab,
    panel,
    until,
)

__all__ = ["lab", "panel"]


def test_voice_site_proof_is_one_request_only_and_not_model_material(panel, monkeypatch):
    monkeypatch.setenv("AGENTHUB_VOICE_SOURCE_KEY", TOKEN)
    monkeypatch.delenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", raising=False)
    _rejected(panel, FRAME)
    scope = "fe" * 32
    now = int(time.time())
    grant = panel.grant
    proof = _proof(grant, issued=now, expires=now + 60, scope_digest=scope)
    packet = FRAME | {"proof": proof}
    panel.authorize.return_value = grant
    panel.provider.text, panel.provider.answer = OPEN, QUESTION
    with panel.open() as ws:
        assert ws.receive_json() == READY
        ws.send_json(packet)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 77})
        done = until(ws, "done")
    assert done["text"] and panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    public = str((done, panel.prompts, panel.spoken, panel.ledger.finish.await_args))
    assert all(part not in public for part in (scope, proof["signature"], TOKEN))
    renewed = replace(grant, request_key=uuid4().hex)
    panel.authorize.return_value = renewed
    fresh = _proof(renewed, issued=now, expires=now + 60, scope_digest=scope)
    assert proof["signature"] != fresh["signature"]
    panel.provider.text, panel.provider.answer = EXAMPLE, "你如何验证结果？"
    with panel.open() as ws:
        assert ws.receive_json() == READY
        ws.send_json(FRAME | {"proof": fresh})
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 80})
        second = until(ws, "done")
    assert second["practice"]["round"] > done["practice"]["round"]
    # Even a relay in compatibility mode may not replay a signed packet on another turn.
    monkeypatch.setenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", "0")
    # Identical source text signed for a *different* repository must not
    # inherit the last answer. The new signature and request are valid.
    next_grant = replace(grant, request_key=uuid4().hex)
    panel.authorize.return_value = next_grant
    other = _proof(next_grant, issued=now, expires=now + 60, scope_digest="dd" * 32)
    previous = len(panel.prompts)
    with panel.open() as ws:
        assert ws.receive_json() == READY
        ws.send_json(FRAME | {"proof": other})
        ws.send_json({"type": "cancel"})
        assert ws.receive_json() == ERROR
    assert len(panel.prompts) == previous
    _rejected(panel, packet)
