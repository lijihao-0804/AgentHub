"""Deterministic gates only. Reuse the offline Coach fixtures and HTTP transport."""

import json

import httpx
import pytest

from scripts import coach_evaluation as gate
from scripts import coach_learning_evaluation as learning
from scripts import coach_receipts as receipts
from tests.unit.test_coach_evaluation import batch, three_turns, uid
from tests.unit.test_coach_learning_evaluation import batch as learning_batch
from tests.unit.test_coach_receipts import sample, transport

__all__ = ["batch", "learning_batch", "sample", "three_turns"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["bindings"][0].update(subject=uid(2)),
        lambda b: b["probes"].append(b["probes"][0]),
        lambda b: b["probes"][0].update(owner_status=404),
        lambda b: b["probes"][0].update(actor_subject=uid(11)),
        lambda b: b["requests"][0].update(subject=uid(12)),
        lambda b: b["runs"][0].update(user_id=uid(2)),
        lambda b: b["runs"][0].update(conversation_id=uid(22)),
        lambda b: b["runs"][0].update(subject=uid(12)),
    ],
)
def test_cross_account_evidence_cannot_be_joined_by_request_alone(batch, mutate):
    assert gate.evaluate(batch, synthetic=True)["passed"]
    mutate(batch)
    assert not gate.evaluate(batch, synthetic=True)["passed"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["turns"][1]["platform"].update(agent_version_id=uid(99)),
        lambda b: b["turns"][1]["platform"].update(sequence=1),
        lambda b: b["turns"][0]["platform"].update(sequence=True),
        lambda b: b["turns"][0]["platform"].update(model_steps=2),
        lambda b: b["turns"][0]["platform"].update(tool_calls=1),
        lambda b: b["turns"][2]["platform"].update(failure_code="FAILED"),
        lambda b: b["turns"][1]["site"].update(request_id=" private-1"),
        lambda b: b["denial"].update(other_subject=uid(3)),
        lambda b: b["denial"].update(subject=uid(6)),
        lambda b: b["resume"].update(thread_id=uid(7)),
        lambda b: b["replay"].update(extra_assistant_messages=1),
        lambda b: b["replay"].update(extra_assistant_messages=False),
        lambda b: b["replay"].update(final_matches=False),
    ],
)
def test_three_turn_corruption(three_turns, mutate):
    three_turns["replay"].update(extra_assistant_messages=0, final_matches=True)
    assert gate.evaluate(three_turns, synthetic=True)["passed"]
    mutate(three_turns)
    result = gate.evaluate(three_turns, synthetic=True)
    assert not result["passed"] and "private-" not in json.dumps(result)


@pytest.fixture
def observed_shape(learning_batch):
    # Only the JSON shape is simulated. No service or model is involved.
    learning_batch["source"] = "observed"
    for row in learning_batch["turns"]:
        row["run"].update(agent_version_id=uid(100), total_tokens=140, failure_code=None)
    assert learning.evaluate(learning_batch)["passed"]
    return learning_batch


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.pop("agent_version_id"),
        lambda r: r.pop("failure_code"),
        lambda r: r.pop("total_tokens"),
        lambda r: r.update(total_tokens=140.0),
        lambda r: r.update(total_tokens=139),
        lambda r: r.update(agent_version_id=uid(101)),
        lambda r: r.update(id=uid(2)),
        lambda r: r.update(failure_code="FAILED"),
        lambda r: r.update(subject_id=uid(2)),
        lambda r: r.update(conversation_id=uid(11)),
        lambda r: r.update(provider_mode="replay"),
    ],
)
def test_learning_get_requires_consistent_evidence(observed_shape, mutate):
    mutate(observed_shape["turns"][0]["run"])
    assert not learning.evaluate(observed_shape)["passed"]


@pytest.mark.parametrize(
    "case,answer",
    [
        (0, "题号=146，轮次=4，提交=17，通过=6。"),
        (0, "题号=215，轮次=2，提交=11，通过=3。"),
        (3, "日期=2026-12-21，逾期=1，今日到期=2，题号=[20,94,70]"),
        (5, '{"queue":{"problem_ids":[42]}}'),
        (2, '{"progress":{"problem_id":76,"rounds":0},"queue":{"problem_ids":[53]}}'),
    ],
)
def test_partial_foreign_markers_even_in_mixed_or_cold_answers(learning_batch, case, answer):
    learning_batch["turns"][case]["run"]["final_output"] = answer
    result = learning.evaluate(learning_batch, synthetic=True)
    assert result["errors"] == {"foreign_answer": 1}
    assert answer not in json.dumps(result, ensure_ascii=False)


def test_projected_foreign_facts_fail_even_when_answer_matches_truth(learning_batch):
    learning_batch["turns"][3]["facts"]["queue"]["problem_ids"][0] = 94
    result = learning.evaluate(learning_batch, synthetic=True)
    assert result["errors"] == {"projection_mismatch": 1, "foreign_projection": 1}


def test_ambiguous_counts_are_wrong_without_claiming_foreign_source(learning_batch):
    learning_batch["turns"][0]["run"]["final_output"] = "题号=146，轮次=4，提交=11，通过=3。"
    assert learning.evaluate(learning_batch, synthetic=True)["errors"] == {"wrong_facts": 1}


@pytest.fixture
def snapshot(sample, monkeypatch):
    data, rows = sample
    data["replay"].update(extra_assistant_messages=0, final_matches=True)
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", uid(4))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", "a" * 64)
    for i, row in enumerate(rows):
        row.update(
            peer_bound=True,
            resolved_spec_hash="a" * 64,
            total_tokens=20,
            event_keys=[[2, "run.started", uid(50 + i)], [8, "run.completed", uid(60 + i)]],
        )
    receipts._check_snapshot(rows)
    return data, rows


@pytest.mark.parametrize("field", ["extra_assistant_messages", "final_matches"])
def test_host_requires_site_replay_evidence(snapshot, field):
    del snapshot[0]["replay"][field]
    with pytest.raises(ValueError):
        receipts.verify(*snapshot, None, require_snapshot=True)


@pytest.mark.parametrize(
    "change",
    [
        {"peer_bound": False},
        {"peer_bound": 1},
        {"resolved_spec_hash": "b" * 64},
        {"agent_version_id": uid(99)},
        {"event_keys": []},
    ],
)
def test_snapshot_requires_an_active_peer_and_pinned_version(snapshot, change):
    snapshot[1][0].update(change)
    with pytest.raises(ValueError):
        receipts._check_snapshot(snapshot[1])


@pytest.mark.parametrize(
    "fault", [None, "missing_frame", "wrong_version", "usage", "wrong_id", "foreign", "wrong_chat"]
)
def test_resume_matches_durable_event_keys_including_legitimate_gaps(snapshot, fault):
    data, rows = snapshot
    upstream = transport(None, [])
    if fault == "missing_frame":
        rows[-1]["event_keys"].insert(1, [3, "message.started", uid(90)])

    def handle(request):
        response = upstream.handle_request(request)
        if response.status_code != 200:
            if request.url.path.endswith("/stream"):
                if fault == "foreign" and request.headers["X-Coach-Subject"] == uid(5):
                    return httpx.Response(200, text="private")
                if fault == "wrong_chat" and uid(6) in request.url.path:
                    return httpx.Response(404, json={**response.json(), "output": "private"})
            return response
        if not request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                json=dict(
                    response.json(),
                    total_input_tokens=15,
                    total_output_tokens=5,
                    total_tokens=21 if fault == "usage" else 20,
                    model_step_count=1,
                    tool_call_count=0,
                    failure_code=None,
                ),
            )
        event = json.loads(response.text.split("data: ")[1])
        first = event["sequence"] == 2
        event.update(
            agent_version_id=uid(99 if fault == "wrong_version" else 4),
            event_id=uid(52 if first or fault == "wrong_id" else 62),
        )
        event["payload"].update(model_step_count=1, tool_call_count=0)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"event: {event['type']}\ndata: {json.dumps(event)}\n\n",
        )

    with httpx.Client(base_url=receipts._ROOT, transport=httpx.MockTransport(handle)) as client:
        if fault:
            with pytest.raises(ValueError):
                receipts.verify(data, rows, client)
        else:
            assert receipts.verify(data, rows, client)["passed"]


@pytest.mark.parametrize(
    "change", [{"extra_runs": 1, "extra_model_calls": 0}, {"final_matches": 1}]
)
def test_verify_rechecks_replay_before_overwriting_deltas(sample, change):
    sample[0]["replay"].update(change)
    with pytest.raises(ValueError):
        receipts.verify(*sample, None)
