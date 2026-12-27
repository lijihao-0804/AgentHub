"""No sockets, providers or database. Exercise the real signer and evaluator."""

import json
import sys
from uuid import uuid4

import httpx
import pytest

from apps.api.coach_grant import verify_learning
from apps.api.coach_learning import LearningGrant
from packages.core.errors.exceptions import AgentHubError
from scripts import coach_probe as probe

KEY = "probe-private-canary-" + "x" * 32


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", KEY)
    monkeypatch.setenv("HTTP_PROXY", "http://invalid.invalid")
    monkeypatch.setattr(sys, "argv", ["coach_probe", "--execute"])
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: pytest.fail("unexpected transport"))


def _invoke(capsys):
    code = probe.main()
    out = capsys.readouterr()
    assert not out.err and KEY not in out.out
    return code, json.loads(out.out)


@pytest.mark.parametrize("args", [[], ["--exec"], ["--execute", "--url", "http://other"]])
def test_only_exact_opt_in(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["coach_probe", *args])
    code, report = _invoke(capsys)
    assert code == (2 if args else 0)
    assert not report["executed"]


@pytest.mark.parametrize("value", [None, "weak", KEY + "\n"])
def test_rejects_invalid_configuration(monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv("AGENTHUB_COACH_TOKEN")
    else:
        monkeypatch.setenv("AGENTHUB_COACH_TOKEN", value)
    assert _invoke(capsys)[0] == 1


def _simulate(monkeypatch, capsys, fault=None):
    from uuid import UUID

    # Supply the probe's existing signer with a separate synthetic site key.
    learning = uuid4().hex
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", learning)
    signer = probe._signed
    monkeypatch.setattr(probe, "_signed", lambda key, *a, **kw: signer(learning, *a, **kw))
    calls, denials, subjects, secrets = [], [], set(), set()
    version = str(uuid4())
    session = {}

    def handle(request):
        url = request.url
        assert (url.scheme, url.host, url.port) == ("http", "127.0.0.1", 18084)
        assert url.path.startswith("/api/v1/coach/conversations/") and not url.query
        assert request.headers["authorization"] == "Bearer " + KEY
        subject = request.headers["x-coach-subject"]
        conversation = url.path.split("/")[5]
        secrets.update((subject, conversation))
        calls.append(request.method)
        if request.method == "PUT":
            assert not request.content
            subjects.add(subject)
            session.clear()
            session.update(owner=subject, thread=str(uuid4()), revoked=False)
            if fault == "redirect":
                return httpx.Response(307, headers={"location": "https://other.invalid"})
            return httpx.Response(
                200,
                json={
                    "conversation_id": conversation,
                    "thread_id": session["thread"],
                },
            )
        if request.method == "DELETE":
            assert session["owner"] == subject
            session["revoked"] = True
            return httpx.Response(500 if fault == "revoke" else 204, text=KEY)
        if session["revoked"] or session["owner"] != subject:
            denials.append("revoked" if session["revoked"] else "foreign")
            return httpx.Response(404)
        if request.method == "GET":
            run = session["run"]
            assert url.path.endswith("/runs/" + run["id"])
            return httpx.Response(200, json=run)
        assert url.path.endswith("/turns/stream") and request.method == "POST"
        if fault == "timeout":
            raise httpx.ReadTimeout(KEY)
        payload = json.loads(request.content)
        secrets.update((payload["input_text"], payload["client_token"]))
        facts = None
        if "learning_context" in payload:
            grant = LearningGrant.model_validate(payload["learning_context"])
            secrets.add(grant.signature)
            try:
                facts = verify_learning(
                    grant,
                    subject_id=UUID(subject),
                    conversation_id=UUID(conversation),
                    client_token=payload["client_token"],
                    problem_id=None,
                )
            except AgentHubError as exc:
                denials.append("expired" if grant.subject_id == subject else "foreign_grant")
                return httpx.Response(exc.status_code)
        if "run" in session:
            assert payload["client_token"] == session["token"]
            assert grant.signature != session["signature"]
            if facts != session["facts"]:
                denials.append("conflict")
                return httpx.Response(409)
            if fault == "replay":
                session["turn"] = str(uuid4())
        else:
            answer = json.dumps(facts) if facts else "未提供学习材料"
            session.update(
                facts=facts,
                token=payload["client_token"],
                turn=str(uuid4()),
                signature=grant.signature if facts else None,
                run=dict(
                    id=str(uuid4()),
                    thread_id=session["thread"],
                    agent_version_id=version,
                    status="SUCCEEDED",
                    failure_code=None,
                    model_step_count=1,
                    tool_call_count=0,
                    total_input_tokens=7,
                    total_output_tokens=2,
                    total_tokens=9,
                    final_output=KEY if fault == "answer" else answer,
                ),
            )
        run = session["run"]
        if fault == "thread":
            run["thread_id"] = str(uuid4())
        if fault == "usage":
            run["total_tokens"] += 1
        if fault == "tool":
            run["tool_call_count"] = 1
        secrets.update((session["turn"], run["id"], session["thread"], version))
        event = {"type": "run.completed", "run_id": str(uuid4()) if fault == "sse" else run["id"]}
        return httpx.Response(
            200,
            text=f": heartbeat\n\nevent: run.completed\ndata: {json.dumps(event)}\n\n",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "X-AgentHub-Run-Id": run["id"],
                "X-AgentHub-Turn-Id": session["turn"],
            },
        )

    def transport(**kwargs):
        assert kwargs == {"trust_env": False, "retries": 0}
        return httpx.MockTransport(handle)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    code, report = _invoke(capsys)
    assert all(secret not in json.dumps(report, ensure_ascii=False) for secret in secrets)
    assert calls.count("PUT") == calls.count("DELETE") > 0
    return code, report, calls, denials, subjects


def test_real_evaluator_and_signed_controls(monkeypatch, capsys):
    code, report, calls, denials, subjects = _simulate(monkeypatch, capsys)
    assert code == 0 and report["passed"] and not report["synthetic"]
    assert report["completed"] == calls.count("PUT") == 6
    assert report["total_tokens"] == 54 and len(subjects) == 2
    assert denials == ["foreign", "expired", "foreign_grant", "conflict"] + ["revoked"] * 7


def test_wrong_live_answers_fail_scoring(monkeypatch, capsys):
    code, report, *_ = _simulate(monkeypatch, capsys, "answer")
    assert code == 1 and report["errors"] == {"insufficient_answer": 6}


@pytest.mark.parametrize(
    "fault,stage",
    [
        ("redirect", "open"),
        ("timeout", "stream"),
        ("sse", "stream"),
        ("thread", "receipt"),
        ("usage", "receipt"),
        ("tool", "receipt"),
        ("replay", "renewal"),
        ("revoke", "revoke"),
    ],
)
def test_fail_closed_without_retries(monkeypatch, capsys, fault, stage):
    code, report, calls, *_ = _simulate(monkeypatch, capsys, fault)
    assert code == 1 and report["stage"] == stage
    assert report["revocation_pending"] == (fault == "revoke")
    assert calls.count("PUT") == 1 and calls[-1] == "DELETE"
    if fault == "timeout":
        assert calls.count("POST") == 1
