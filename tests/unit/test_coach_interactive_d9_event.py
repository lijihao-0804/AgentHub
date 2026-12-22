"""Synthetic loopback receipts only. No external network or model access."""

import json
from uuid import uuid4

import httpx
import pytest

from apps.api.coach_input import CoachTurn
from scripts.coach_interactive_event_eval import evaluate


def _probe(fault=""):
    version, thread = str(uuid4()), str(uuid4())
    requests, bodies, runs, bindings = [], [], {}, {}
    labels, values = ["青松", "白桦", "红枫"], [-37, 52, 84]

    def handler(req):
        requests.append(req)
        path = req.url.path
        if req.method == "PUT":
            return httpx.Response(
                200, json=dict(conversation_id=path.split("/")[-1], thread_id=thread)
            )
        if req.method == "DELETE":
            return httpx.Response(500 if fault == "delete" else 204)
        if req.method == "GET":
            run = runs[path.split("/")[-1]]
            if fault == "overwrite" and len(runs) == 3 and run["id"] == next(iter(runs)):
                run["interactive_view"]["blocks"][0]["title"] = "已替换"
            return httpx.Response(200, json=run)
        body = json.loads(req.content)
        if path.endswith("/resolve"):
            receipt = bindings[body["client_token"]].copy()
            if fault == "resolve":
                receipt["turn_id"] = str(uuid4())
            return httpx.Response(200, json=receipt)
        bodies.append(body)
        if fault == "timeout":
            raise httpx.ReadTimeout("synthetic-sensitive-value")
        run, turn = str(uuid4()), str(uuid4())
        bindings[body["client_token"]] = dict(thread_id=thread, run_id=run, turn_id=turn)
        answer = "三项变化量见柱状图。"
        chart = dict(type="bars", title="库存变化", labels=labels.copy(), values=values.copy())
        if "view_event" in body:
            i = body["view_event"]["frame"]
            if fault == "ignore":
                i = 2
            answer = f"{labels[i]}={values[i]}"
            if fault == "mixed":
                answer += "，白桦=52"
            if fault == "expression":
                answer = "红枫=8*4"
            if fault == "title":
                chart["title"] = "白桦变化"
            if fault == "sign":
                answer = answer.replace("-", "")
            if fault != "copied":
                chart.update(labels=[labels[i]], values=[values[i]])
        elif fault == "source":
            chart["values"][1] = 0
        final = dict(status="SUCCEEDED", model_step_count=1, tool_call_count=0, output=answer)
        runs[run] = dict(
            id=run,
            thread_id=thread,
            agent_version_id=version,
            status="SUCCEEDED",
            failure_code=None,
            model_step_count=1,
            tool_call_count=0,
            total_input_tokens=9,
            total_output_tokens=3,
            total_tokens=12,
            final_output=answer,
            interactive_view={"v": 1, "blocks": [chart]},
        )
        if fault == "version":
            runs[run]["agent_version_id"] = str(uuid4())
        if fault == "thread":
            runs[run]["thread_id"] = str(uuid4())
        if fault == "final":
            final["output"] = "另一份终稿"
        usage = dict(input_tokens=8 if fault == "usage" else 9, output_tokens=3, total_tokens=12)
        events = [("run.started", {}), ("usage", usage), ("run.completed", final)]
        frames = []
        for seq, (name, payload) in enumerate(events, 1):
            event = dict(
                type=name,
                payload=payload,
                sequence=seq,
                run_id=run,
                agent_version_id=version,
                event_id=str(uuid4()),
            )
            frames.append(f"event: {name}\ndata: {json.dumps(event)}\n\n")
        if fault == "stream":
            frames.pop()
        return httpx.Response(
            200,
            content="".join(frames),
            headers={
                "content-type": "text/event-stream",
                "x-agenthub-run-id": run,
                "x-agenthub-turn-id": turn,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = evaluate(client, version)
    assert requests[-1].method == "DELETE"
    assert sum(req.method == "DELETE" for req in requests) == 1
    assert len({req.headers["x-coach-subject"] for req in requests}) == 1
    assert len({req.headers["x-request-id"] for req in requests}) == len(requests)
    assert len(bodies) == report["attempted"] <= 3
    assert "synthetic-sensitive-value" not in str(report)
    assert not any(key in str(report) for key in runs)
    return report, bodies, runs


def test_same_question_different_source_selection():
    report, bodies, runs = _probe()
    assert report == dict(
        passed=True,
        stage="done",
        attempted=3,
        completed=3,
        revoked=True,
        input_tokens=27,
        output_tokens=9,
        selections=2,
        source_unchanged=True,
    )
    assert len({b["client_token"] for b in bodies}) == 3
    for body in bodies:
        CoachTurn.model_validate(body)
    assert "view_event" not in bodies[0]
    assert bodies[1]["input_text"] == bodies[2]["input_text"]
    for b, index in zip(bodies[1:], (2, 0), strict=True):
        assert set(b) == {"client_token", "study_mode", "presentation", "input_text", "view_event"}
        assert b["view_event"] == dict(run_id=next(iter(runs)), block=0, frame=index)
        assert not any(s in b["input_text"] for s in ("青松", "白桦", "红枫", "37", "52", "84"))


@pytest.mark.parametrize(
    ("fault", "stage", "attempts"),
    [
        ("timeout", "stream", 1),
        ("stream", "stream", 1),
        ("resolve", "resolve", 1),
        ("version", "receipt", 1),
        ("thread", "receipt", 1),
        ("final", "receipt", 1),
        ("usage", "receipt", 1),
        ("source", "source_card", 1),
        ("copied", "selected_card", 2),
        ("mixed", "selected_answer", 2),
        ("expression", "selected_answer", 2),
        ("title", "selected_card", 2),
        ("ignore", "selected_answer", 3),
        ("sign", "selected_answer", 3),
        ("overwrite", "source_readback", 3),
        ("delete", "revoke", 3),
    ],
)
def test_fail_closed_no_retry(fault, stage, attempts, capsys):
    report, _, _ = _probe(fault)
    assert not report["passed"]
    assert report["revoked"] == (fault != "delete")
    assert report["stage"] == stage and report["attempted"] == attempts
    assert capsys.readouterr() == ("", "")
