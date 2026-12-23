"""Local operator probe. python -m scripts.coach_probe --execute incurs model usage.

Simulates the site signer for fixed synthetic facts, not site authorization.
Only aggregate evidence leaves memory. Token totals cover verified GETs, not billing.
Revocation blocks access, not storage.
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

from packages.agent_runtime.presentation import CoachOutputParser
from packages.model_gateway.contracts import has_visible_content
from scripts.coach_evaluation import _count, _reject_constant, _unique_object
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


def _public_answer(output):
    """The Coach wire must already be stripped of private presentation controls."""
    if type(output) is not str or not has_visible_content(output):
        return False
    if re.search(r"[\ud800-\udfff]", output):
        return False
    parser = CoachOutputParser(("interactive_v1",))
    return parser.feed(output) + parser.finish() == output


def _validate_run(run, run_id, thread):
    _require(run["id"] == run_id and run["thread_id"] == thread)
    _id(run["agent_version_id"])
    _require(run["status"] == "SUCCEEDED" and run["failure_code"] is None)
    _require(type(run["tool_call_count"]) is int and run["tool_call_count"] == 0)
    for field in ("model_step_count", "total_input_tokens", "total_output_tokens", "total_tokens"):
        _require(type(run[field]) is int and run[field] > 0)
    _require(run["model_step_count"] == 1 and run.get("provider_mode", "live") == "live")
    _require(_public_answer(run["final_output"]))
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


def _decode(data):
    return json.loads(data, object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def _receipt(response, *, api=False):
    _require(response.status_code == 200)
    _require(response.headers["content-type"].split(";")[0] == "text/event-stream")
    run = _id(response.headers["x-agenthub-run-id"])
    turn = _id(response.headers["x-agenthub-turn-id"])
    _require(run != turn)
    events = []
    text = response.content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    _require(text.endswith("\n\n"))
    for frame in text.split("\n\n"):
        lines = [line for line in frame.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        name, data = lines
        _require(data.startswith("data: "))
        event = _decode(data[6:])
        _require(name == "event: " + event["type"] and event["run_id"] == run)
        events.append(event)
    _require(events and events[-1]["type"] == "run.completed")
    # Legacy offline streams have only an ID pair and no API request envelope.
    if (
        not api
        and "x-request-id" not in response.headers
        and events == [{"type": "run.completed", "run_id": run}]
    ):
        return run, turn, None
    _require(len(events) >= 2 and events[0]["type"] == "run.started")
    version = _id(events[0]["agent_version_id"])
    cursor, seen = 0, set()
    usage = None
    preview = []
    for i, event in enumerate(events):
        _require(_count(event, "sequence") > cursor and event["agent_version_id"] == version)
        cursor = event["sequence"]
        event_id = _id(event["event_id"])
        _require(event_id not in seen)
        seen.add(event_id)
        kind = event["type"]
        if 0 < i < len(events) - 1:
            _require(not kind.startswith(("run.", "tool.", "approval.")))
        if kind == "usage":
            _require(usage is None and isinstance(event["payload"], dict))
            usage = event["payload"]
        if kind == "message.delta":
            delta = event["payload"].get("delta")
            _require(type(delta) is str)
            preview.append(delta)
    final = events[-1]["payload"]
    _require(final["status"] == "SUCCEEDED" and _count(final, "model_step_count") == 1)
    _require(_count(final, "tool_call_count") == 0)
    output = final.get("output")
    _require(_public_answer(output))
    # Only a single model step without tools is accepted here. Replays omit
    # deltas entirely. Never infer first-token timing from a buffered receipt.
    _require(not preview or "".join(preview) == output)
    return run, turn, (version, output, usage)


def _match_stream(evidence, result):
    if evidence is None:
        return
    version, output, usage = evidence
    _require(version == result["agent_version_id"] and output == result["final_output"])
    if usage is not None:
        if usage.get("cached_tokens") is not None:
            _require(_count(usage, "cached_tokens") <= result["total_input_tokens"])
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            key = "total_" + field if field != "total_tokens" else field
            _require(_count(usage, field) == result[key])


_DENIALS = {
    404: ("THREAD_NOT_FOUND", "The thread was not found."),
    403: ("FORBIDDEN", "Coach access denied."),
    409: (
        "THREAD_TURN_IDEMPOTENCY_CONFLICT",
        "The submission token is already bound to different input.",
    ),
}


def _check_denial(response, rid, *, api=False):
    if not api and not response.content and "x-request-id" not in response.headers:
        return
    code, message = _DENIALS[response.status_code]
    _require(
        _decode(response.content)
        == {"error": {"code": code, "message": message, "request_id": rid}}
    )


def _case(client, key, sample, subjects, report, *, controls):
    owner = subjects[sample["account"]]
    other = subjects["B" if sample["account"] == "A" else "A"]
    conversation = str(uuid4())
    path = _ROOT + conversation
    body = {"input_text": sample["input_text"], "client_token": uuid4().hex}
    stream = "/turns/stream"

    def request(stage, method, suffix="", expected=200, *, subject=owner, **kwargs):
        report["stage"] = stage
        rid = str(uuid4())
        if suffix == stream:
            report["stream_requests"] += 1
        response = client.request(
            method,
            path + suffix,
            headers={"X-Coach-Subject": subject, "X-Request-ID": rid},
            **kwargs,
        )
        _require(response.status_code == expected)
        if expected in _DENIALS:
            _check_denial(response, rid, api=api)
        return response

    def signed(**options):
        return _signed(key, owner, conversation, body, sample["facts"], **options)

    api = False
    report["revocation_pending"] = True
    try:
        opened = request("open", "PUT")
        api = "x-request-id" in opened.headers
        binding = _decode(opened.content)
        _require(binding["conversation_id"] == conversation)
        thread = _id(binding["thread_id"])
        payload = signed(age=10) if "facts" in sample else body
        report["attempted"] += 1
        original = _receipt(request("stream", "POST", stream, json=payload), api=api)
        run_id, turn_id, evidence = original
        if evidence is not None:
            resolved = request(
                "resolve", "POST", "/turns/resolve", json={"client_token": body["client_token"]}
            )
            _require(
                _decode(resolved.content) == dict(thread_id=thread, run_id=run_id, turn_id=turn_id)
            )
        target = "/runs/" + run_id
        receipt = request("receipt", "GET", target)
        run = _decode(receipt.content)
        _validate_run(run, run_id, thread)
        _match_stream(evidence, run)
        for field in ("total_input_tokens", "total_output_tokens", "total_tokens"):
            report[field] += run[field]
        if controls:
            request("foreign_read", "GET", target, 404, subject=other)
            request("expired", "POST", stream, 403, json=signed(age=100))
            foreign = _signed(key, other, conversation, body, sample["facts"])
            request("foreign_grant", "POST", stream, 403, json=foreign)
            replay = request("renewal", "POST", stream, json=signed())
            _require(_receipt(replay, api=api) == original)
            changed = {"progress": {**sample["facts"]["progress"], "rounds": 3}}
            conflict = _signed(key, owner, conversation, body, changed)
            request("changed_facts", "POST", stream, 409, json=conflict)
            replay_run = _decode(request("replay_receipt", "GET", target).content)
            _validate_run(replay_run, run_id, thread)
            _require(replay_run == run)
        row = {
            "turn_id": turn_id,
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
    version = os.environ.get("AGENTHUB_COACH_VERSION_ID")
    if version is not None:
        _id(version)
    rows = []
    seen = set(subjects.values())
    with _client(key) as client:
        for index, sample in enumerate(samples):
            rows.append(_case(client, key, sample, subjects, report, controls=index == 0))
            row = rows[-1]
            run = row["run"]
            version = version or run["agent_version_id"]
            _require(run["agent_version_id"] == version)
            for identity in (row["conversation_id"], row["turn_id"], run["thread_id"], run["id"]):
                _require(identity not in seen and identity != version)
                seen.add(identity)
            report["completed"] = len(rows)
    report["stage"] = "evaluation"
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


def main():
    if sys.argv[1:] != ["--execute"]:
        print(json.dumps({"executed": False, "requires": "--execute", "cases": 6}))
        return 2 if sys.argv[1:] else 0
    report = {"passed": False, "stage": "configuration", "completed": 0, "synthetic_facts": True}
    report.update(
        attempted=0, stream_requests=0, total_tokens=0, total_input_tokens=0, total_output_tokens=0
    )
    try:
        _execute(report)
    except (Exception, KeyboardInterrupt):
        # Never print exceptions, response text, URLs, signed grants or headers.
        report["passed"] = False
    print(json.dumps(report))
    return int(not report["passed"])


if __name__ == "__main__":
    sys.exit(main())
