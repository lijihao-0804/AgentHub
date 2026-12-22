"""Local proof of request binding, redaction and partial lesson progress."""

import json
import sys
from uuid import uuid4

import httpx
import pytest

from scripts import coach_lesson_probe as probe


@pytest.mark.parametrize("args", [[], ["--execute", "--url", "https://invalid"], ["--exec"]])
def test_probe_only_executes_with_exact_opt_in(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["probe", *args])
    monkeypatch.setattr(probe, "_client", lambda *_: pytest.fail("unexpected client"))
    assert probe.main() == (2 if args else 0)
    assert json.loads(capsys.readouterr().out)["executed"] is False


@pytest.mark.parametrize(
    ("fault", "completed", "phase"),
    [
        (None, 9, "finished"),
        ("rubric", 9, "finished"),
        ("timeout", 8, "stream"),
        ("wrong_version", 1, "receipt"),
        ("reused_run", 1, "stream"),
        ("wrong_thread", 1, "resolve"),
        ("wrong_usage", 1, "receipt"),
        ("tool", 1, "receipt"),
        ("revoke", 7, "revoke"),
        ("redirect", 0, "bind"),
    ],
)
def test_lesson_probe_never_retries_or_loses_earlier_checks(
    monkeypatch, capsys, fault, completed, phase
):
    key, version = uuid4().hex, str(uuid4())
    state, sample_ids, conversations, cleaned = {}, [], [], []
    secrets = [key, version]
    samples = probe.cases()
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", key)
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", version)
    monkeypatch.setattr(sys, "argv", ["probe", "--execute"])

    def handler(request):
        assert str(request.url).startswith("http://127.0.0.1:18084/api/v1/coach/conversations/")
        assert request.headers["authorization"] == "Bearer " + key
        subject = request.headers["x-coach-subject"]
        conversation = request.url.path.split("/")[5]
        if request.method == "PUT":
            assert conversation not in conversations
            conversations.append(conversation)
            state.update(subject=subject, conversation=conversation, thread=str(uuid4()))
            secrets.extend([subject, conversation, state["thread"]])
            if fault == "redirect":
                return httpx.Response(307, headers={"Location": "https://invalid"})
            return httpx.Response(
                200, json=dict(conversation_id=conversation, thread_id=state["thread"])
            )
        assert state["subject"] == subject and state["conversation"] == conversation
        if request.method == "DELETE":
            cleaned.append(conversation)
            return httpx.Response(503 if fault == "revoke" else 204)
        if request.url.path.endswith("/stream"):
            body = json.loads(request.content)
            token = body.pop("client_token")
            assert token not in secrets
            secrets.append(token)
            sample = samples[len(sample_ids)]
            assert sample["body"] == body
            sample_ids.append(sample["id"])
            if fault == "timeout" and len(sample_ids) == 9:
                raise httpx.ReadTimeout(key)
            turn = str(uuid4())
            run = state["run"] if fault == "reused_run" and len(sample_ids) == 2 else str(uuid4())
            secrets.extend([run, turn, body["input_text"]])
            state.update(run=run, turn=turn, token=token)
            event = {"run_id": run, "type": "run.completed"}
            return httpx.Response(
                200,
                text=f"event: run.completed\ndata: {json.dumps(event)}\n\n",
                headers={
                    "content-type": "text/event-stream",
                    "x-agenthub-run-id": run,
                    "x-agenthub-turn-id": turn,
                },
            )
        corrupt = fault if len(sample_ids) == 2 else None
        if request.url.path.endswith("/resolve"):
            assert json.loads(request.content) == {"client_token": state["token"]}
            return httpx.Response(
                200,
                json=dict(
                    thread_id=str(uuid4()) if corrupt == "wrong_thread" else state["thread"],
                    run_id=state["run"],
                    turn_id=state["turn"],
                ),
            )
        assert request.method == "GET" and request.url.path.endswith("/runs/" + state["run"])
        return httpx.Response(
            200,
            json=dict(
                id=state["run"],
                thread_id=state["thread"],
                agent_version_id=str(uuid4()) if corrupt == "wrong_version" else version,
                final_output="PRIVATE_REDACTED",
                failure_code=None,
                status="SUCCEEDED",
                tool_call_count=int(corrupt == "tool"),
                model_step_count=1,
                total_input_tokens=12,
                total_output_tokens=5,
                total_tokens=18 if corrupt == "wrong_usage" else 17,
            ),
        )

    def transport(**kwargs):
        assert kwargs == {"retries": 0, "trust_env": False}
        return httpx.MockTransport(handler)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    if fault != "rubric":
        monkeypatch.setattr(probe, "grade", lambda *args: [])
    assert probe.main() == int(fault is not None)
    output = capsys.readouterr()
    assert not output.err and all(s not in output.out for s in [*secrets, "PRIVATE_REDACTED"])
    *progress, final = map(json.loads, output.out.splitlines())
    assert final["completed"] == len(progress) == completed
    assert [r["completed"] for r in progress] == list(range(1, completed + 1))
    assert final["stage"] == phase and final["terminal"] is True
    assert final["missing"] == [r["id"] for r in samples[completed:]]
    assert final["total_input_tokens"] == 12 * completed
    assert final["total_output_tokens"] == 5 * completed
    assert final["revocation_pending"] == (fault == "revoke")
    assert final["passed"] == (fault is None)
    assert len(sample_ids) == len(set(sample_ids)) == final["attempted"]
    assert cleaned == conversations
    if not fault:
        assert len(cleaned) == 3
    if fault == "timeout":
        assert final["attempted"] == 9 and final["cleared"] == 8
