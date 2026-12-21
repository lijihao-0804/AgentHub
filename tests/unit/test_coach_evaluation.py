"""Synthetic fixtures only. No services, credentials or production receipts."""

import json
from copy import deepcopy
from uuid import UUID

import pytest

from scripts.coach_evaluation import evaluate, main


def uid(number):
    return str(UUID(int=number))


@pytest.fixture
def batch():
    return {
        "schema_version": 1,
        "source": "synthetic",
        "bindings": [
            {
                "user_id": uid(i),
                "subject": uid(i + 10),
                "conversation_id": uid(i + 20),
                "thread_id": uid(i + 30),
                "replay_thread_id": uid(i + 30),
            }
            for i in (1, 2)
        ],
        "probes": [
            {
                "actor_id": uid(3 - i),
                "conversation_id": uid(i + 20),
                "resource": resource,
                "owner_status": 200,
                "status": 404,
                "disclosed": False,
            }
            for i in (1, 2)
            for resource in ("put", "message", "run", "tool")
        ],
        "requests": [
            {
                "user_id": uid(i),
                "conversation_id": uid(i + 20),
                "request_id": "same-private-request",
                "settlements": 1,
                "quota_debits": 1,
                "assistant_messages": 1,
                "problem_id": 146,
                "hint_verified": True,
                "backend": "agenthub" if i == 1 else "local_fallback",
                "run_id": uid(41) if i == 1 else None,
            }
            for i in (1, 2)
        ],
        "runs": [
            {
                "run_id": uid(41),
                "agent_version_id": uid(51),
                "status": "SUCCEEDED",
                "provider_mode": "live",
                "model_steps": 2,
                "input_tokens": 10,
                "output_tokens": 5,
                "tool_calls": 1,
                "tool_name": "get_problem",
                "tool_problem_id": 146,
            }
        ],
    }


def check(batch):
    return evaluate(batch, synthetic=True)


def test_same_request_id_across_users_and_separate_backends(batch):
    assert check(batch) == {
        "passed": True,
        "synthetic": True,
        "conversations": 2,
        "probes": 8,
        "requests": 2,
        "verified_runs": 1,
        "local_fallbacks": 1,
        "errors": {},
    }
    assert not evaluate(batch)["passed"]


@pytest.mark.parametrize(
    ("section", "index", "field", "value"),
    [
        ("bindings", 0, "subject", uid(12)),
        ("bindings", 0, "subject", "not-a-uuid"),
        ("bindings", 0, "conversation_id", uid(22)),
        ("bindings", 0, "replay_thread_id", uid(32)),
        ("probes", 0, "actor_id", uid(1)),
        ("probes", 0, "status", 403),
        ("probes", 1, "status", 200),
        ("probes", 2, "disclosed", True),
        ("probes", 3, "owner_status", 404),
        ("requests", 0, "conversation_id", uid(22)),
        ("requests", 0, "hint_verified", 1),
        ("requests", 0, "run_id", uid(42)),
        ("requests", 0, "settlements", 2),
        ("requests", 1, "quota_debits", 2),
        ("requests", 0, "assistant_messages", 0),
        ("requests", 1, "run_id", uid(41)),
        ("runs", 0, "status", "FAILED"),
        ("runs", 0, "provider_mode", "mock"),
        ("runs", 0, "provider_mode", "replay"),
        ("runs", 0, "model_steps", True),
        ("runs", 0, "input_tokens", 0),
        ("runs", 0, "output_tokens", 0),
        ("runs", 0, "tool_calls", 2),
        ("runs", 0, "tool_name", "other"),
        ("runs", 0, "tool_problem_id", 147),
    ],
)
def test_reject_invalid_evidence(batch, section, index, field, value):
    batch[section][index][field] = value
    assert not check(batch)["passed"]


def test_thread_cannot_be_shared_even_with_stable_replay(batch):
    batch["bindings"][0].update(thread_id=uid(32), replay_thread_id=uid(32))
    assert check(batch)["errors"]["binding_collision"] == 1


def test_missing_probe_cannot_be_hidden_by_duplicate(batch):
    batch["probes"][0] = batch["probes"][1]
    assert check(batch)["errors"]["missing_probes"] == 1


def test_local_success_is_not_platform_evidence(batch):
    batch["requests"].pop(0)
    batch["runs"].clear()
    result = check(batch)
    assert result["errors"] == {"missing_platform_146": 1}
    assert result["local_fallbacks"] == 1


def test_other_problem_is_not_baseline(batch):
    batch["requests"][0]["problem_id"] = batch["runs"][0]["tool_problem_id"] = 1
    assert check(batch)["errors"] == {"missing_platform_146": 1}


def test_run_cannot_back_two_requests(batch):
    batch["requests"][1].update(backend="agenthub", run_id=uid(41))
    assert check(batch)["errors"]["unverified_run"] == 1


@pytest.mark.parametrize("section", ["requests", "runs"])
def test_duplicate_final_rows(batch, section):
    batch[section].append(deepcopy(batch[section][-1]))
    assert not check(batch)["passed"]


def test_missing_fields_fail_closed(batch):
    for section in ("bindings", "probes", "requests", "runs"):
        for field in batch[section][-1]:
            partial = deepcopy(batch)
            del partial[section][-1][field]
            assert not check(partial)["passed"], field


def test_cli_redaction(batch, tmp_path, capsys):
    path = tmp_path / "secret-path.json"
    batch["requests"][0]["content"] = "secret-content"
    path.write_text(json.dumps(batch), encoding="utf-8")
    assert main(["--synthetic", str(path)]) == 0
    assert main([str(path)]) == 1
    for raw in ('{"secret":1,"secret":2}', "secret-content"):
        path.write_text(raw, encoding="utf-8")
        assert main([str(path)]) == 2
    captured = capsys.readouterr()
    assert not captured.err
    assert "secret" not in captured.out
    assert "same-private-request" not in captured.out
    assert uid(41) not in captured.out
    assert [json.loads(line)["passed"] for line in captured.out.splitlines()] == [
        True,
        False,
        False,
        False,
    ]


@pytest.fixture
def three_turns():
    turns = []
    for i in range(1, 4):
        identity = {
            "subject": uid(1),
            "conversation_id": uid(2),
            "thread_id": uid(3),
            "turn_id": uid(10 + i),
            "run_id": uid(20 + i),
            "client_token": f"{i:032x}",
        }
        turns.append(
            {
                "site": {
                    **identity,
                    "request_id": f"private-{i}",
                    "backend": "agenthub",
                    "settlements": 1,
                    "quota_debits": 1,
                    "assistant_messages": 1,
                },
                "platform": {
                    **identity,
                    "agent_version_id": uid(4),
                    "status": "SUCCEEDED",
                    "provider_mode": "live",
                    "model_steps": 1,
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            }
        )
    return {
        "schema_version": 2,
        "source": "synthetic",
        "turns": turns,
        "replay": {
            **identity,
            "request_id": "private-3",
            "same_input": True,
            "status": 200,
            "extra_quota_debits": 0,
            "extra_settlements": 0,
            "extra_runs": 0,
            "extra_model_calls": 0,
        },
        "denial": {
            "run_id": uid(21),
            "conversation_id": uid(2),
            "other_subject": uid(6),
            "other_conversation_id": uid(7),
            "owner_status": 200,
            "other_subject_status": 404,
            "other_conversation_status": 404,
            "disclosed": False,
        },
        "resume": {
            "run_id": uid(22),
            "returned_run_id": uid(22),
            "conversation_id": uid(2),
            "status": 200,
            "disconnected": True,
            "last_sequence": 2,
            "after_sequence": 2,
            "sequences": [4, 7],
            "terminal_sequence": 7,
            "final_matches": True,
        },
    }


def test_turn_report(three_turns):
    assert not evaluate(three_turns)["passed"]
    assert check(three_turns) == {
        "passed": True,
        "synthetic": True,
        "turns": 3,
        "model_steps": 3,
        "input_tokens": 30,
        "output_tokens": 15,
        "errors": {},
    }
    three_turns["turns"].pop()
    assert not check(three_turns)["passed"]


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("site", "backend", "local_fallback"),
        ("site", "quota_debits", 2),
        ("platform", "status", "FAILED"),
        ("platform", "provider_mode", "mock"),
        ("platform", "input_tokens", 0),
        ("platform", "output_tokens", True),
        ("platform", "model_steps", 0),
        ("platform", "thread_id", uid(8)),
        ("platform", "client_token", "A" * 32),
        ("platform", "run_id", uid(22)),
        ("replay", "request_id", "private-1"),
        ("replay", "same_input", False),
        ("replay", "extra_quota_debits", 1),
        ("replay", "extra_settlements", 1),
        ("replay", "extra_runs", 1),
        ("replay", "extra_model_calls", 1),
        ("denial", "other_subject", uid(1)),
        ("denial", "other_subject_status", 200),
        ("denial", "other_conversation_status", 200),
        ("denial", "owner_status", 404),
        ("denial", "disclosed", True),
        ("denial", "run_id", uid(9)),
        ("resume", "returned_run_id", uid(21)),
        ("resume", "after_sequence", 1),
        ("resume", "sequences", [2, 7]),
        ("resume", "sequences", [4, 4, 7]),
        ("resume", "sequences", [4, 3, 7]),
        ("resume", "sequences", []),
        ("resume", "terminal_sequence", 8),
        ("resume", "final_matches", False),
        ("resume", "disconnected", False),
    ],
)
def test_turn_failures(three_turns, section, field, value):
    row = three_turns["turns"][0].get(section) or three_turns[section]
    row[field] = value
    assert not check(three_turns)["passed"]
    del row[field]
    assert not check(three_turns)["passed"]


@pytest.mark.parametrize(
    "field",
    ["thread_id", "subject", "conversation_id", "run_id", "turn_id", "client_token", "request_id"],
)
def test_turn_invariants(three_turns, field):
    first, second, _ = three_turns["turns"]
    for source in first:
        if field in second[source]:
            second[source][field] = (
                uid(99)
                if field in ("thread_id", "subject", "conversation_id")
                else first[source][field]
            )
    assert not check(three_turns)["passed"]
