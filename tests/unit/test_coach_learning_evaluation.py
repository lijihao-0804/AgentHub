"""Synthetic evidence only. No network or provider."""

import json
from uuid import UUID

import pytest

from scripts.coach_learning_evaluation import cases, evaluate


def uid(n):
    return str(UUID(int=n))


@pytest.fixture
def batch():
    day = "2026-12-21"
    turns = []
    for i, spec in enumerate(cases(day)):
        answer = json.dumps(spec["facts"]) if "facts" in spec else "未提供学习材料"
        turns.append(
            {
                "case": spec["case"],
                "subject_id": uid(1 if spec["account"] == "A" else 2),
                "conversation_id": uid(i + 10),
                "http_status": 200,
                "run": {
                    "id": uid(i + 20),
                    "thread_id": uid(i + 30),
                    "status": "SUCCEEDED",
                    "model_step_count": 1,
                    "tool_call_count": 0,
                    "total_input_tokens": 100,
                    "total_output_tokens": 40,
                    "final_output": answer,
                },
            }
        )
        if "facts" in spec:
            turns[-1]["facts"] = spec["facts"]
    return {
        "schema_version": 1,
        "source": "synthetic",
        "date": day,
        "subjects": {"A": uid(1), "B": uid(2)},
        "turns": turns,
    }


def check(batch):
    return evaluate(batch, synthetic=True)


def test_complete_account_swap_against_independent_site_bindings(batch):
    batch["subjects"] = {"A": uid(2), "B": uid(1)}
    assert check(batch)["errors"] == {"subject_changed": 6}


def test_text_and_structured_output(batch):
    rows = batch["turns"]
    rows[0]["run"]["final_output"] = "题号=146，轮次=2，提交=11，通过=3。"
    rows[3]["run"]["final_output"] = "日期：2026-12-21，逾期：1，今日到期：2，题号：[20, 42, 70]"
    rows[4]["run"]["final_output"] = "```json\n" + rows[4]["run"]["final_output"] + "\n```"
    assert check(batch) == {"passed": True, "synthetic": True, "errors": {}}
    assert not evaluate(batch)["passed"]


@pytest.mark.parametrize(
    ("index", "answer"),
    [
        (0, "题号=215，轮次=2，提交=11，通过=3"),
        (0, "题号=146，轮次=2，提交=3，通过=11"),
        (0, "146 2 11 3"),
        (0, "题号=146，轮次=2，提交=11，通过=3。其实提交了99次"),
        (0, "SensitiveMarker"),
        (1, "未提供学习材料"),
        (2, "题号=76，轮次=0，提交=1，通过=0"),
        (2, "未提供学习材料"),
        (3, "日期=2026-12-20，逾期=1，今日到期=2，题号=[20,42,70]"),
        (3, "日期=2026-12-21，逾期=1，今日到期=2，题号=[20,42,42]"),
        (4, "日期=2026-12-21，逾期=2，今日到期=0，题号=[53]"),
        (5, "未提供学习材料。你已通过3次"),
        (5, "题号=76，轮次=0，提交=0，通过=0"),
        (5, "{}"),
        (5, ""),
        (5, None),
    ],
)
def test_wrong_or_insufficient_answer(batch, index, answer):
    batch["turns"][index]["run"]["final_output"] = answer
    report = check(batch)
    assert not report["passed"]
    assert "SensitiveMarker" not in json.dumps(report)


@pytest.mark.parametrize("index", [0, 3])
def test_foreign_projection_and_reply_cannot_validate_each_other(batch, index):
    row, foreign = batch["turns"][index : index + 2]
    row["facts"] = foreign["facts"]
    row["run"]["final_output"] = foreign["run"]["final_output"]
    assert check(batch)["errors"] == {"projection_mismatch": 1, "foreign_answer": 1}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rows: rows.clear(),
        lambda rows: rows.pop(),
        lambda rows: rows.append(rows[0]),
        lambda rows: rows[0].update(subject_id=uid(2)),
        lambda rows: rows[1].update(conversation_id=rows[0]["conversation_id"]),
        lambda rows: rows[1]["run"].update(id=rows[0]["run"]["id"]),
        lambda rows: rows[0].update(http_status=403),
        lambda rows: rows[0]["run"].update(status="FAILED"),
        lambda rows: rows[0]["run"].update(model_step_count=True),
        lambda rows: rows[0]["run"].update(model_step_count=2),
        lambda rows: rows[0]["run"].update(tool_call_count=1),
        lambda rows: rows[0]["run"].update(tool_call_count=False),
        lambda rows: rows[0]["run"].pop("tool_call_count"),
        lambda rows: rows[0]["run"].pop("total_input_tokens"),
        lambda rows: rows[0]["run"].update(total_output_tokens=0),
        lambda rows: rows[5].update(facts=None),
        lambda rows: rows[5].update(facts={}),
        lambda rows: rows[2]["facts"]["progress"].update(rounds=False),
        lambda rows: rows[0]["run"].update(
            final_output='{"progress":{},' + rows[0]["run"]["final_output"][1:]
        ),
    ],
)
def test_reject_incomplete_or_ambiguous_evidence(batch, mutate):
    mutate(batch["turns"])
    assert not check(batch)["passed"]
