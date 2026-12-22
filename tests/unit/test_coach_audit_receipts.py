"""Synthetic audit checks. No database, service, provider or real receipt."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.streaming.sse import event_to_sse
from scripts import coach_evaluation as gate
from scripts import coach_probe as probe
from scripts import coach_receipts as receipts
from tests.unit.test_coach_evaluation import batch, three_turns, uid
from tests.unit.test_coach_probe import KEY, _simulate
from tests.unit.test_coach_receipts import sample
from tests.unit.test_coach_v1_evidence import snapshot

__all__ = ["batch", "sample", "snapshot", "three_turns"]


@pytest.mark.parametrize(
    "change",
    [
        {"total_tokens": 11},
        {"total_input_tokens": 0},
        {"model_step_count": 2},
        {"tool_call_count": True},
        {"tool_call_count": 1},
    ],
)
def test_conflicting_raw_counts(three_turns, change):
    three_turns["turns"][0]["platform"].update(change)
    assert not gate.evaluate(three_turns, synthetic=True)["passed"]


def test_failed_legacy_hint_is_not_a_verified_success(batch):
    batch["runs"][0]["failure_code"] = "FAILED"
    assert not gate.evaluate(batch, synthetic=True)["passed"]


@pytest.mark.parametrize("section", ["resume", "denial"])
def test_wrong_probe_turn(three_turns, section):
    three_turns[section].update(turn_id=uid(13))
    assert not gate.evaluate(three_turns, synthetic=True)["passed"]


@pytest.mark.parametrize(
    "key",
    [
        [3, "run.failed", uid(85)],
        [3, "tool.completed", uid(85)],
        [2, "message.started", uid(85)],
        [3, "message.started", uid(51)],
    ],
)
def test_non_replayed_turn_also_needs_consistent_history(snapshot, key):
    rows = snapshot[1]
    rows[0]["event_keys"].insert(1, key)
    with pytest.raises(ValueError):
        receipts._check_snapshot(rows)


def _stream(fault=None):
    def frame(seq, kind, **payload):
        return event_to_sse(
            AgentEvent(
                sequence=seq,
                type=kind,
                request_id="synthetic",
                run_id=uid(1),
                agent_version_id=uid(9 if fault == "version" and seq == 5 else 3),
                event_id=uid(seq + 10),
                timestamp=datetime.now(UTC),
                payload=payload,
            )
        )

    body = frame(1, "run.started", status="RUNNING", model_step_count=0, tool_call_count=0)
    if fault == "failed":
        body += frame(2, "run.failed", status="FAILED")
    body += frame(
        3, "usage", input_tokens=2, output_tokens=1, total_tokens=4 if fault == "usage" else 3
    )
    body += frame(
        3 if fault == "cursor" else 5,
        "run.completed",
        status="SUCCEEDED",
        model_step_count=1,
        tool_call_count=0,
        output="private",
    )
    if fault == "truncated":
        body = body.rstrip()
    if fault == "duplicate":
        body = body.replace('"sequence":5', '"sequence":6,"sequence":5')
    return httpx.Response(
        200,
        text=body,
        headers={
            "content-type": "text/event-stream",
            "x-request-id": uid(4),
            "x-agenthub-run-id": uid(1),
            "x-agenthub-turn-id": uid(2),
        },
    )


@pytest.mark.parametrize("fault", ["failed", "cursor", "version", "truncated", "duplicate"])
def test_corrupt_events(fault):
    with pytest.raises(ValueError):
        probe._receipt(_stream(fault))


@pytest.mark.parametrize("fault", [None, "usage", "answer"])
def test_stream_agrees_with_get(fault):
    run, turn, evidence = probe._receipt(_stream(fault))
    assert (run, turn) == (uid(1), uid(2))
    result = dict(
        final_output="changed" if fault == "answer" else "private",
        agent_version_id=uid(3),
        total_tokens=3,
        total_input_tokens=2,
        total_output_tokens=1,
    )
    if fault:
        with pytest.raises(ValueError):
            probe._match_stream(evidence, result)
    else:
        probe._match_stream(evidence, result)


def test_foreign_read_cannot_disclose_content_in_404():
    error = dict(request_id=uid(1), code="THREAD_NOT_FOUND", message="The thread was not found.")
    probe._check_denial(httpx.Response(404, json={"error": error}), uid(1))
    with pytest.raises(ValueError):
        probe._check_denial(httpx.Response(404, json={"error": error, "output": "private"}), uid(1))


def test_partial_cost_and_exit_status_on_replay_mismatch(monkeypatch, capsys):
    monkeypatch.setattr(probe.sys, "argv", ["probe", "--execute"])
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", KEY)
    monkeypatch.delenv("AGENTHUB_COACH_VERSION_ID", raising=False)
    code, report, *_ = _simulate(monkeypatch, capsys, "replay")
    assert code == 1 and not report["passed"] and report["completed"] == 0
    assert report["attempted"] == 1 and report["stream_requests"] == 4
    assert report["total_tokens"] == 9
    assert KEY not in json.dumps(report)


@pytest.mark.parametrize("change", [{"tool_count": 1}, {"cached_tokens": 16}, {"model_round": 2}])
def test_impossible_step_metadata(sample, change):
    first = sample[1][0]
    first["safe_metadata"].update(change)
    with pytest.raises(ValueError):
        receipts.platform(first)


def test_bound_api_does_not_downgrade_to_an_empty_denial_or_id_only_stream():
    with pytest.raises(ValueError):
        probe._check_denial(httpx.Response(404), uid(1), api=True)
    event = json.dumps(dict(type="run.completed", run_id=uid(1)))
    headers = dict(_stream().headers)
    del headers["x-request-id"]
    response = httpx.Response(200, headers=headers, text=f"event: run.completed\ndata: {event}\n\n")
    with pytest.raises(ValueError):
        probe._receipt(response, api=True)
