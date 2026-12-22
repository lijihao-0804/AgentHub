"""Local operator probe. python -m scripts.coach_probe --execute incurs model usage.

Simulates the site signer for fixed synthetic facts, not site authorization.
Only aggregate evidence leaves memory. Revocation blocks access, not storage.
"""

import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx

from scripts.coach_learning_evaluation import cases, evaluate

_ROOT = "http://127.0.0.1:18084/api/v1/coach/conversations/"


def _require(condition):
    if not condition:
        raise ValueError("Invalid probe receipt")


def _id(value):
    parsed = UUID(value)
    _require(parsed.int and str(parsed) == value)
    return value


def _client(key):
    _require(len(key) >= 32 and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", key))
    return httpx.Client(
        headers={"Authorization": "Bearer " + key},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(120, connect=3),
        transport=httpx.HTTPTransport(retries=0, trust_env=False),
    )


def _validate_run(run, run_id, thread):
    _require(run["id"] == run_id and run["thread_id"] == thread)
    _id(run["agent_version_id"])
    _require(run["status"] == "SUCCEEDED" and run["failure_code"] is None)
    _require(type(run["tool_call_count"]) is int and run["tool_call_count"] == 0)
    for field in ("model_step_count", "total_input_tokens", "total_output_tokens", "total_tokens"):
        _require(type(run[field]) is int and run[field] > 0)
    _require(run["model_step_count"] == 1)
    _require(run["total_tokens"] == run["total_input_tokens"] + run["total_output_tokens"])


def _signed(key, owner, conversation, body, facts, age=0):
    issued = int(time.time()) - age
    grant = {
        "subject_id": owner,
        "conversation_id": conversation,
        "client_token": body["client_token"],
        "issued_at": issued,
        "expires_at": issued + 90,
        "facts": facts,
    }
    wire = json.dumps(grant, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    grant["signature"] = hmac.new(
        key.encode(), b"coach-learning-v1\n" + wire.encode(), hashlib.sha256
    ).hexdigest()
    return {**body, "learning_context": grant}


def _receipt(response):
    _require(response.headers["content-type"].split(";")[0] == "text/event-stream")
    run = _id(response.headers["x-agenthub-run-id"])
    turn = _id(response.headers["x-agenthub-turn-id"])
    _require(run != turn)
    events = []
    for frame in response.text.replace("\r\n", "\n").split("\n\n"):
        if not frame or frame.startswith(":"):
            continue
        name, data = frame.split("\n")
        _require(data.startswith("data: "))
        event = json.loads(data[6:])
        _require(name == "event: " + event["type"] and event["run_id"] == run)
        events.append(event["type"])
    _require(events and events[-1] == "run.completed" and events.count("run.completed") == 1)
    return run, turn


def _case(client, key, sample, subjects, report, *, controls):
    owner = subjects[sample["account"]]
    other = subjects["B" if sample["account"] == "A" else "A"]
    conversation = str(uuid4())
    path = _ROOT + conversation
    body = {"input_text": sample["input_text"], "client_token": uuid4().hex}
    stream = "/turns/stream"

    def request(stage, method, suffix="", expected=200, *, subject=owner, **kwargs):
        report["stage"] = stage
        response = client.request(
            method, path + suffix, headers={"X-Coach-Subject": subject}, **kwargs
        )
        _require(response.status_code == expected)
        return response

    def signed(**options):
        return _signed(key, owner, conversation, body, sample["facts"], **options)

    report["revocation_pending"] = True
    try:
        binding = request("open", "PUT").json()
        _require(binding["conversation_id"] == conversation)
        thread = _id(binding["thread_id"])
        payload = signed(age=10) if "facts" in sample else body
        run_id, turn_id = _receipt(request("stream", "POST", stream, json=payload))
        target = "/runs/" + run_id
        if controls:
            request("foreign_read", "GET", target, 404, subject=other)
            request("expired", "POST", stream, 403, json=signed(age=100))
            foreign = _signed(key, other, conversation, body, sample["facts"])
            request("foreign_grant", "POST", stream, 403, json=foreign)
            replay = request("renewal", "POST", stream, json=signed())
            _require(_receipt(replay) == (run_id, turn_id))
            changed = {"progress": {**sample["facts"]["progress"], "rounds": 3}}
            conflict = _signed(key, owner, conversation, body, changed)
            request("changed_facts", "POST", stream, 409, json=conflict)
        receipt = request("receipt", "GET", target)
        run = receipt.json()
        _validate_run(run, run_id, thread)
        row = {
            "case": sample["case"],
            "subject_id": owner,
            "conversation_id": conversation,
            "http_status": receipt.status_code,
            "run": run,
        }
        if "learning_context" in payload:
            row["facts"] = payload["learning_context"]["facts"]
    finally:
        previous = report["stage"]
        request("revoke", "DELETE", expected=204)
        report["revocation_pending"] = False
        report["stage"] = previous
    request("revoked_read", "GET", target, 404)
    if controls:
        request("revoked_replay", "POST", stream, 404, json=signed())
    return row


def _execute(report):
    key = os.environ["AGENTHUB_COACH_TOKEN"]
    day = datetime.now(UTC).date().isoformat()
    subjects = {account: str(uuid4()) for account in ("A", "B")}
    samples = cases(day)
    _require(len(samples) == 6)
    rows = []
    with _client(key) as client:
        for index, sample in enumerate(samples):
            rows.append(_case(client, key, sample, subjects, report, controls=index == 0))
            report["completed"] = len(rows)
    report["stage"] = "evaluation"
    _require(len({row["run"]["agent_version_id"] for row in rows}) == 1)
    result = evaluate(
        {
            "schema_version": 1,
            "source": "observed",
            "date": day,
            "subjects": subjects,
            "turns": rows,
        }
    )
    report.update(result)
    report["total_tokens"] = sum(row["run"]["total_tokens"] for row in rows)


def main():
    if sys.argv[1:] != ["--execute"]:
        print(json.dumps({"executed": False, "requires": "--execute", "cases": 6}))
        return 2 if sys.argv[1:] else 0
    report = {"passed": False, "stage": "configuration", "completed": 0, "synthetic_facts": True}
    try:
        _execute(report)
    except (Exception, KeyboardInterrupt):
        # Never print exceptions, response text, URLs, signed grants or headers.
        report["passed"] = False
    print(json.dumps(report))
    return int(not report["passed"])


if __name__ == "__main__":
    sys.exit(main())
