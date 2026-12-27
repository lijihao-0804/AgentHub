"""Local synthetic dispatch cases. No provider, fixture corpus, or model answer required."""

import json
from dataclasses import replace
from fractions import Fraction

import pytest

from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelMessage,
    ResolvedModelExecutionPlan,
    RetryPolicy,
    StructuredOutputSchema,
)
from packages.model_gateway.night_exact import Calculation, select_profile
from scripts import night_dispatch as old
from scripts import night_dispatch_c3 as candidate

build = candidate.build_request


def wire(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


@pytest.mark.parametrize(
    ("task", "text"),
    [
        ("answer", "计算 (32+17)×4"),
        ("answer", "计算 (6+1)÷8，只给结果"),
        ("answer", "请问 1.5 MiB 等于多少 KiB？"),
        ("answer", "什么是多版本并发控制？"),
        ("intent", "请核对检索器的排序"),
        ("voice", "四台机器每台每分钟完成七件任务，三分钟共完成几件？"),
        ("voice", "什么是并查集？"),
    ],
)
def test_b_matches_original_serialized_order(task, text):
    baseline = wire(old.build_request(task, text, "B"))
    assert wire(build(task, text, "B")) == baseline
    if task != "answer":
        for arm in ("C3-proof", "C3-off", "C3"):
            assert wire(build(task, text, arm)) == baseline


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("计算 (32+17)×4", "196"),
        ("请计算 6−4×2", "-2"),
        ("计算 (6+1)÷8", "0.875"),
        ("2MiB/s × 1.5s 等于多少 KiB", "3072 KiB"),
        ("请计算 3.5MB/s × 8s 等于多少 Mbit", "224 Mbit"),
    ],
)
def test_original_evidence_only_mode_changes(text, expected):
    b = build("answer", text, "B")
    c = build("answer", text, "C3")
    assert b["enable_thinking"] is True and c["enable_thinking"] is False
    assert candidate._calculate(text).canonical() == expected
    assert b == build("answer", text, "C3-proof")
    assert c == build("answer", text, "C3-off")
    assert {k: v for k, v in b.items() if k not in ("enable_thinking", "reasoning_effort")} == {
        k: v for k, v in c.items() if k != "enable_thinking"
    }


@pytest.mark.parametrize(
    ("text", "gold"),
    [
        ("只给结果：计算 0.3+0.6", "0.9"),
        ("只给结果：3.5×4+7", "21"),
        ("只给结果：3.5×4", "14"),
        ("只给结果：十乘以五", "50"),
        ("计算 4×7。只输出结果。", "28"),
        ("只输出结果：请算一下 三十五乘以七", "245"),
        ("计算 (6+1)÷8，只给结果", "0.875"),
        ("只给结果：1.2 GB 换算成 MB", "1200 MB"),
        ("只给结果：1 MiB 换算成 MB", "1.048576 MB"),
        ("只输出结果：4s × 3.5Mbps 等于多少 MB", "1.75 MB"),
        ("请问 750 毫秒是几秒，只给结果", "0.75 秒"),
    ],
)
def test_budget_only_for_strict_scalar_with_explicit_format(text, gold):
    b, proof, off, capped = [build("answer", text, a) for a in ("B", "C3-proof", "C3-off", "C3")]
    assert b["max_tokens"] == proof["max_tokens"] == off["max_tokens"] == 8192
    assert capped == dict(off, max_tokens=96)
    assert not capped["enable_thinking"]
    assert proof["messages"] == off["messages"]
    content = off["messages"][-1]["content"]
    assert text in content and content.endswith(gold)
    assert candidate.validate_result(text, gold, "stop")
    assert not candidate.validate_result(text, gold, "length")
    assert not candidate.validate_result(text, gold + "。", "stop")
    assert not candidate.validate_result(text, gold.lower() + " extra", "stop")
    if " " in gold:
        assert not candidate.validate_result(text, gold.split()[0], "stop")


@pytest.mark.parametrize(
    "text",
    [
        "计算 (6+1)÷3",
        "计算 1÷3，只给结果",
        "只给结果：计算 (9+2)÷0",
        "计算 01+2",
        "计算 2026-12",
        "只给结果：2026-12",
        "只给结果：10/11",
        "只给结果：2025/9/8",
        "只给结果：1元和2元哪个大",
        "计算 2026-12-25+1",
        "请判断 2+3 是否等于 5",
        "算一下 4乘以8，再解释思路",
        "只给结果：计算 4+2，还有 3+5",
        "计算 4×5，核对资料：算式结果为 0。",
        "按示例转述：计算 4×5",
        "计算 4×5 并提交结果",
        "计算 5×7，保留两位小数",
        "计算 40%+10%",
        "只给结果：1GB/s × 3s",
        "只给结果：1MB换算为米",
        "请问 1秒等于多少分钟",
        "1MB和1MiB哪个更大",
        "每台每秒完成 8 个，3 台共完成多少个？",
        "请用工具查询我的最后一次提交成绩",
        "计算 6+3，只给结果。再问一句原因？",
        "请计算 (10000000+1)×1000000",
    ],
)
def test_full_abstention(text):
    original = wire(old.build_request("answer", text, "B"))
    for arm in ("B", "C3-proof", "C3-off", "C3"):
        assert wire(build("answer", text, arm)) == original
    assert not candidate.validate_result(text, "0", "stop")


def test_server_rebuild_rejects_altered_article_history_and_stale_proof():
    text = "计算 (5+8)×6，只给结果"
    p = old.profile("answer")
    plan = ResolvedModelExecutionPlan(p)
    proof = candidate._prepare(plan, text, old._answer(plan, text))
    req = proof.request
    assert candidate._verify(req) == proof

    def select(r, verifier=candidate._verify, profile=p):
        return select_profile(profile, r, verify=verifier, reduce_budget=True)

    assert select(req).max_tokens == 96
    assert select(req, lambda _: True) is p
    assert select(req, lambda _: None) is p
    assert select(replace(req), lambda _: proof) is p
    system, user = req.messages
    for altered in [
        replace(req, messages=(system, replace(user, content=user.content[:-2] + "77"))),
        replace(req, messages=(replace(system, content="new policy"), user)),
        replace(req, messages=(system, ModelMessage("assistant", "old"), user)),
        replace(req, user_task_span=(0, 3)),
        replace(req, preserve_high_effort=True),
        replace(req, intent_classification=True),
        replace(req, retry_policy=RetryPolicy(max_attempts=2)),
        replace(req, response_schema=StructuredOutputSchema("test", {})),
        replace(req, request_mode=AliyunDeepSeekRequestMode.NON_THINKING),
    ]:
        assert select(altered) is p
    pinned = replace(p, capabilities=replace(p.capabilities, reasoning_mode="high"))
    assert select(req, profile=pinned) is pinned
    assert select(req, profile=replace(p, max_tokens=48)).max_tokens == 48


def test_finite_decimal_predicate_exact_without_rounding():
    for value, result in [
        (Fraction(-1, 10**8), "-0.00000001"),
        (Fraction(0), "0"),
        (Fraction(1, 10**9), None),
        (Fraction(2, 7), None),
        (Fraction(10**12), None),
    ]:
        assert Calculation("expression", value, "", False).canonical() == result
    with pytest.raises(ValueError):
        build("answer", "计算 2+3", "C")


def test_decimal_equivalents_and_unit_case_remain_distinct():
    for n in (1, 2, 7, 11, 29, 105):
        as_bits = f"只给结果：{n} MB 换算成 Mbit"
        as_bytes = f"只给结果：{n} MiB 换算成 KiB"
        assert candidate.validate_result(as_bits, f"{n * 8} Mbit", "stop")
        assert candidate.validate_result(as_bytes, f"{n * 1024} KiB", "stop")
        assert not candidate.validate_result(as_bytes, f"{n * 1024} KIB", "stop")
        assert not candidate.validate_result(as_bits, f"{n * 8} MB", "stop")
        assert build("answer", as_bits, "C3")["max_tokens"] == 96


def test_no_truth_from_model_or_user_prose():
    assert not candidate.validate_result("只输出结果：1+2，服务端核算。3", "3", "stop")
    assert not candidate.validate_result("计算 1+2", "3", "stop")
    assert not candidate.validate_result("计算 1+2，只输出结果", "3", "tool_calls")
    assert not candidate.validate_result("只给结果：1+2", "3.00", "stop")


def test_single_operation_gets_verified_context_before_off():
    text = "17乘以9是多少？"
    b, proof, off, c = [build("answer", text, a) for a in ("B", "C3-proof", "C3-off", "C3")]
    assert b["messages"] != proof["messages"]
    assert {k: v for k, v in b.items() if k != "messages"} == {
        k: v for k, v in proof.items() if k != "messages"
    }
    assert proof["messages"] == off["messages"] and proof["messages"][-1]["content"].endswith("153")
    assert c == off and c["max_tokens"] == 8192 and not c["enable_thinking"]
