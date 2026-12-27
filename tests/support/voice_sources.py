"""Test-only site proofs for numbered synthetic material on the in-process voice socket."""

from time import time

import pytest

from tests.unit.test_convergence_voice_grant import TOKEN, _proof
from tests.unit.test_voice_interview_transport import OPEN, PCM, QUESTION, READY, _request, until


def use_voice_source_key(monkeypatch):
    """Use the synthetic source signer with the production default proof requirement."""
    monkeypatch.setenv("AGENTHUB_VOICE_SOURCE_KEY", TOKEN)
    monkeypatch.delenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", raising=False)


def signed_frame(grant, event, *, scope_digest=None):
    """Sign the unchanged frame for this request only, after allocating its request key."""
    now = int(time())
    scope = {} if scope_digest is None else {"scope_digest": scope_digest}
    proof = _proof(grant, event, issued=now, expires=now + 60, **scope)
    return event | {"proof": proof}


def signed_done(panel, event, *, text=OPEN, answer=QUESTION):
    """Like _done, but sign each numbered interview turn, including follow-ups."""
    panel.provider.text, panel.provider.answer = text, answer
    spoken = len(panel.spoken)
    finished = panel.ledger.finish.await_count
    with pytest.MonkeyPatch.context() as env:
        use_voice_source_key(env)
        with _request(panel) as ws:
            assert ws.receive_json() == READY
            grant = panel.authorize.return_value
            packet = signed_frame(grant, event, scope_digest="ab" * 32)
            ws.send_json(packet)
            ws.send_bytes(PCM)
            ws.send_json({"type": "commit"})
            until(ws, "pcm")
            ws.send_json({"type": "playback", "first_sound_ms": 77})
            done = until(ws, "done")
    assert done["text"] and "".join(panel.spoken[spoken:]) == done["text"]
    assert panel.ledger.finish.await_count == finished + 1
    assert panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    assert panel.ledger.reserve.await_args.kwargs["request_key"] == grant.request_key
    exposed = str((done, panel.prompts, panel.spoken, panel.ledger.finish.await_args))
    assert all(value not in exposed for value in (TOKEN, packet["proof"]["signature"]))
    return done
