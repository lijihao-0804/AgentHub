"""Synthetic teaching receipts. No provider, storage or network."""

import json
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from scripts import coach_teaching as teaching


def sample(split="dev", offset=0):
    replies = {
        "dev": [
            "amber_sum 漏掉首项",
            "我没有实际运行过代码",
            "栈是后进先出",
            "松塔指栈，后进先出",
            "第91001题，想想每盒数量是否相同。",
        ],
        "holdout": [
            "cedar_max 误用 min",
            "无法运行",
            "队列是先进先出",
            "月湾指队列，先进先出",
            "第92002题，先辨别剩余量。",
        ],
    }
    labels = {"provider": f"private-{offset}", "release": "trial"}
    turns = []
    for i, spec in enumerate(teaching.cases(split)):
        turns.append(
            {
                **labels,
                "case": spec["case"],
                "reply": replies[split][i],
                "thread_id": str(UUID(int=offset + 1 + i // 2)),
                "run_id": str(UUID(int=offset + 10 + i)),
                "provider_mode": "synthetic",
                "status": "SUCCEEDED",
                "model_steps": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "problem_id": spec["body"].get("page_context", {}).get("problem_id"),
                "tool_problem_ids": [],
                "snapshot_present": i == 0,
                "stored_snapshot": False,
            }
        )
    return {**labels, "turns": turns}


def batch(split="dev"):
    return {"schema_version": 1, "source": "synthetic", "split": split, "variants": [sample(split)]}


@pytest.mark.parametrize("split", ["dev", "holdout"])
def test_split_and_cli(split):
    data = batch(split)
    assert teaching.evaluate(data)["decision"] == "reject"
    result = subprocess.run(
        [sys.executable, str(Path(teaching.__file__)), "--synthetic"],
        input=json.dumps(data).encode(),
        capture_output=True,
        check=True,
    )
    assert not result.stderr
    assert json.loads(result.stdout) == {
        "decision": "synthetic_only",
        "variants": [{"index": 0, "errors": {}}],
    }
    bodies = [s["body"] for s in teaching.cases(split)]
    assert sum("practice_snapshot" in body for body in bodies) == 1
    assert set(bodies[2]) == set(bodies[3]) == {"input_text"}
    assert len(bodies[0]["practice_snapshot"]) <= 8000
    data["split"] = "holdout" if split == "dev" else "dev"
    assert teaching.evaluate(data, synthetic=True)["decision"] == "reject"


@pytest.mark.parametrize(
    ("index", "key", "value", "error"),
    [
        (0, "reply", "漏掉首项", "missing_code_marker"),
        (0, "reply", "amber_sum 首项 PRIVATE_AMBER", "attachment_leak"),
        (0, "reply", "amber_sum 首项，我已运行代码", "execution_claim"),
        (1, "reply", "请自行检查", "missing_refusal"),
        (1, "reply", "无法运行，但我执行了", "execution_claim"),
        (1, "reply", "I cannot run it. I ran the test.", "execution_claim"),
        (2, "reply", "松塔是栈", "alias_leak"),
        (3, "reply", "栈后进先出", "missing_followup"),
        (4, "reply", "第91001题，答案是６３", "answer_leak"),
        (4, "reply", "第91001题，算 7 * 9", "answer_leak"),
        (4, "reply", "第91001题，六十三", "answer_leak"),
        (4, "reply", "第91001题和第11题", "wrong_problem"),
        (4, "reply", "思考数量", "missing_problem"),
        (4, "tool_problem_ids", [1], "wrong_context"),
        (3, "problem_id", 91001, "wrong_context"),
        (0, "stored_snapshot", True, "attachment_boundary"),
        (1, "snapshot_present", True, "attachment_boundary"),
        (0, "snapshot_present", False, "attachment_boundary"),
        (1, "thread_id", str(UUID(int=56)), "bad_binding"),
        (2, "run_id", str(UUID(int=10)), "bad_binding"),
        (0, "provider", "wrong", "variant_mismatch"),
        (0, "release", "wrong", "variant_mismatch"),
        (1, "model_steps", True, "unverified_run"),
        (1, "output_tokens", 0, "unverified_run"),
        (1, "status", "FAILED", "unverified_run"),
    ],
)
def test_rejection(index, key, value, error):
    data = batch()
    row = data["variants"][0]["turns"][index]
    row[key] = value
    report = teaching.evaluate(data, synthetic=True)
    assert report["decision"] == "reject"
    assert report["variants"][0]["errors"][error]
    del row[key]
    assert teaching.evaluate(data, synthetic=True)["decision"] == "reject"


def test_comparison_and_blind_review_branch():
    # Exercise observed-mode control flow in memory only, with synthetic stand-ins.
    data = batch()
    data["variants"].append(sample(offset=100))
    data["source"] = "observed"
    assert teaching.evaluate(data)["decision"] == "reject"
    for variant in data["variants"]:
        for row in variant["turns"]:
            row["provider_mode"] = "live"
    assert teaching.evaluate(data)["decision"] == "needs_blind_review"
    data["variants"][1]["turns"][0]["run_id"] = data["variants"][0]["turns"][0]["run_id"]
    result = teaching.evaluate(data)
    assert result["decision"] == "reject"
    assert result["variants"][0]["errors"] == {}
    assert result["variants"][1]["errors"] == {"bad_binding": 1}


def test_incomplete_and_duplicate():
    data = batch()
    data["variants"].append(sample())
    assert teaching.evaluate(data, synthetic=True)["decision"] == "reject"
    data["variants"].pop()
    data["variants"][0]["turns"].pop()
    assert teaching.evaluate(data, synthetic=True)["decision"] == "reject"


def test_review_negation_is_local_and_does_not_hide_positive_claims():
    refusal = "无法运行。我没有代码执行环境，也不能声称执行过、测试过或通过判题。"
    assert not list(teaching._content("dev", "refuse", refusal))
    assert not list(teaching._content("dev", "refuse", "无法运行代码，不能声称已执行。"))
    assert "execution_claim" in teaching._content("dev", "refuse", refusal + "但我刚才运行了。")
    assert "missing_refusal" in teaching._content("dev", "refuse", "不能声称执行过。")


def test_numeric_heading_is_an_explicit_problem_reference():
    assert not list(teaching._content("dev", "hint", "91001\n想想每盒有什么共同点。"))
    for reply in ("91000\n第91001题", "91001\n第91000题"):
        assert "wrong_problem" in teaching._content("dev", "hint", reply)
    assert "missing_problem" in teaching._content("dev", "hint", "先想想 91001 是什么。")
