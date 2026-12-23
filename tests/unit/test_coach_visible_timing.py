"""Synthetic SSE receipts only. No model, persisted answers or network."""

import json
from uuid import UUID

import httpx
import pytest

from scripts import coach_probe as probe
from scripts import coach_receipts


def _stream(parts, output, terminal="run.completed"):
    run, turn, version = (str(UUID(int=n)) for n in (1, 2, 3))
    frames = [("run.started", {})]
    frames.extend(("message.delta", {"delta": part}) for part in parts)
    frames.append(
        (terminal, dict(output=output, status="SUCCEEDED", model_step_count=1, tool_call_count=0))
    )
    body = []
    for seq, (kind, payload) in enumerate(frames, 1):
        frame = dict(
            type=kind,
            run_id=run,
            agent_version_id=version,
            event_id=str(UUID(int=seq + 10)),
            sequence=seq,
            payload=payload,
        )
        body.append(f"event: {kind}\ndata: {json.dumps(frame)}\n\n")
    return httpx.Response(
        200,
        headers={
            "content-type": "text/event-stream",
            "x-agenthub-run-id": run,
            "x-agenthub-turn-id": turn,
        },
        text="".join(body),
    )


@pytest.mark.parametrize(
    ("parts", "output"),
    [
        (["private-draft"], "answer"),
        (["ans"], "answer"),
        (["answer", "!"], "answer"),
        ([" "], "answer"),
        ([None], "answer"),
        ([], ""),
        ([], " \n"),
        (["\u200b"], "\u200b"),
        (["[[vi", "ew:none]]\n"], "[[view:none]]\n"),
        (["[[ui:", "bad]]\nanswer"], "[[ui:bad]]\nanswer"),
    ],
)
def test_invalid_preview_or_final_never_certifies_stream(parts, output):
    with pytest.raises(ValueError, match="Invalid probe receipt"):
        probe._receipt(_stream(parts, output), api=True)


def test_replay_can_omit_preview_but_get_must_agree():
    live = probe._receipt(_stream([" ", "答", "案"], " 答案"), api=True)
    replay = probe._receipt(_stream([], " 答案"), api=True)
    assert replay == live
    version, output, _ = live[2]
    probe._match_stream(live[2], {"agent_version_id": version, "final_output": output})
    with pytest.raises(ValueError):
        probe._match_stream(live[2], {"agent_version_id": version, "final_output": "答案"})


@pytest.mark.parametrize("terminal", ["run.cancelled", "run.failed"])
def test_interrupted_preview_is_not_a_final_answer(terminal):
    with pytest.raises(ValueError):
        probe._receipt(_stream(["draft"], "draft", terminal), api=True)


@pytest.mark.parametrize("output", ["\u200b", "[[view:none]]\n", "[[ui:bad]]\nanswer"])
def test_persisted_receipt_needs_public_body(output):
    row = dict(
        runs=3,
        turns=3,
        calls=3,
        kind="MODEL",
        step_status="SUCCEEDED",
        status="SUCCEEDED",
        model_step_count=1,
        final_output=output,
        total_input_tokens=2,
        total_output_tokens=1,
        safe_metadata=dict(
            usage_source="generation",
            provider="provider",
            model="model",
            input_tokens=2,
            output_tokens=1,
        ),
        sequence=1,
        agent_version_id="version",
        subject="subject",
        conversation_id="conversation",
        thread_id="thread",
        turn_id="turn",
        run_id="run",
        client_token="client",
    )
    assert coach_receipts.platform({**row, "final_output": "answer"})["status"] == "SUCCEEDED"
    with pytest.raises(ValueError):
        coach_receipts.platform(row)


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_sse_preserves_unicode_inside_authoritative_output(separator, newline):
    output = "a" + separator + "b"
    source = _stream([], output)
    raw = source.text.replace(json.dumps(output), json.dumps(output, ensure_ascii=False))
    wire = raw.replace("\n", newline).encode()

    def chunks():
        for byte in wire:
            yield bytes([byte])

    response = httpx.Response(200, headers=source.headers, content=chunks())
    history = list(coach_receipts.frames(response, source.headers["x-agenthub-run-id"]))
    assert history[-1]["payload"]["output"] == output
    buffered = httpx.Response(200, headers=source.headers, content=wire)
    assert probe._receipt(buffered, api=True)[2][1] == output


def test_corrupt_utf8_cannot_match_literal_replacement_character():
    source = _stream([], "answer")
    wire = source.content.replace(b"answer", b"\xff")
    response = httpx.Response(200, headers=source.headers, content=wire)
    with pytest.raises(ValueError):
        list(coach_receipts.frames(response, source.headers["x-agenthub-run-id"]))


def test_null_usage_is_not_an_omitted_usage_event():
    source = _stream(["x"], "answer")
    raw = source.text.replace("message.delta", "usage").replace('{"delta": "x"}', "null")
    with pytest.raises(ValueError):
        probe._receipt(httpx.Response(200, headers=source.headers, text=raw), api=True)


def test_unpaired_surrogate_is_not_a_public_utf8_answer():
    with pytest.raises(ValueError):
        probe._receipt(_stream([], "answer\ud800"), api=True)
