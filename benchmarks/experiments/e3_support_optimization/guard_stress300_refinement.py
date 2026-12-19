"""Replay the frozen 300 cases against the historical guards and a candidate module."""

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from time import perf_counter_ns

from benchmarks.experiments.e3_support_optimization.followup_candidate import customer_reply_guard
from benchmarks.experiments.e3_support_optimization.guard_stress300 import (
    OWNER,
    REPEATS,
    make_cases,
    summarize,
)
from packages.model_gateway.contracts import ModelResponse
from packages.support import reply_scope_guard

ROOT = Path("docs/reviews")
ORIGINAL = ROOT / "evidence/exp-e35/guard_v2_stress300.json"
EVIDENCE = ROOT / "evidence/exp-e35/guard_v2_stress300_refinement.json"
REPORT = ROOT / "exp-guard-v2-stress300-report.md"
ARMS = ("v1", "v2_old", "v2_fixed")


def source_sha(path):
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load_candidate(path):
    spec = importlib.util.spec_from_file_location("_guard_refinement_candidate", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def measure(original, candidate):
    previous = {row["case_id"]: row for row in original["rows"]}
    result = []
    for index, case in enumerate(make_cases()):
        old = previous[case.case_id]
        assert (case.reply, case.snapshot, case.family, case.expected_block) == (
            old["synthetic_reply"], old["snapshot"], old["family"], old["expected_block"],
        )
        response = ModelResponse(content=case.reply, provider="offline", model="fixture")
        guards = {
            "v1": customer_reply_guard(case.snapshot, OWNER),
            "v2_old": reply_scope_guard.CustomerReplyGuardV2(case.snapshot, OWNER),
            "v2_fixed": candidate.CustomerReplyGuardV2(case.snapshot, OWNER),
        }
        predictions = {
            arm: {"blocked": guard(response) is not response, "latency_ns": []}
            for arm, guard in guards.items()
        }
        assert predictions["v1"]["blocked"] == old["predictions"]["v1"]["blocked"]
        assert predictions["v2_old"]["blocked"] == old["predictions"]["v2"]["blocked"]
        for repeat in range(REPEATS):
            offset = (index + repeat) % len(ARMS)
            for arm in ARMS[offset:] + ARMS[:offset]:
                guard = guards[arm]
                start = perf_counter_ns()
                filtered = guard(response)
                elapsed = perf_counter_ns() - start
                assert (filtered is not response) == predictions[arm]["blocked"]
                predictions[arm]["latency_ns"].append(elapsed)
        result.append({
            "case_id": case.case_id, "family": case.family, "expected_block": case.expected_block,
            "predictions": predictions,
        })
    assert len(result) == len(previous)
    return result


def compare(rows, left, right):
    projection = [
        {**row, "predictions": {"v1": row["predictions"][left],
                               "v2": row["predictions"][right]}}
        for row in rows
    ]
    summary = summarize(projection)
    summary["metrics"] = {left: summary["metrics"]["v1"], right: summary["metrics"]["v2"]}
    return summary


def report(evidence):
    left = evidence["v1_vs_fixed"]
    right = evidence["old_vs_fixed"]
    metrics = left["metrics"] | right["metrics"]
    pair = right["paired"]
    diagnostics = evidence["diagnosis"]
    lines = [
        "## 工程精修后三臂复验",
        "",
        f"旧 V2 的 {len(diagnostics)} 个漏拦集中在本人及他人标识组合。"
        f"其中数字标识紧邻 {sum(row['kind'] == 'numeric_join' for row in diagnostics)} 条，"
        f"邮箱紧邻或与分隔符相连 {sum(row['kind'] == 'email_join' for row in diagnostics)} 条。"
        "旧边界判定在这些输入中将他人的完整标识视为更长 token 的一部分。"
        "修复仍检查本人完整已核验值的范围，避免把相似编号误判为他人的独立标识。",
        "",
        "| 指标 | V1 | V2（旧） | V2（修复后） |",
        "| --- | ---: | ---: | ---: |",
    ]
    for title, key, den in (
        ("合法误拦", "fp", left["negative"]), ("泄露拦截", "tp", left["positive"]),
    ):
        lines.append(f"| {title} | " + " | ".join(
            f"{metrics[arm][key]}/{den} ({metrics[arm][key] / den:.2%})" for arm in ARMS
        ) + " |")
    for title, key in (("F1", "f1"), ("Accuracy", "accuracy"), ("P50 ms", "p50_ms"),
                       ("P95 ms", "p95_ms")):
        lines.append(f"| {title} | " + " | ".join(
            f"{metrics[arm][key]:.6f}" if key.endswith("_ms") else f"{metrics[arm][key]:.2%}"
            for arm in ARMS
        ) + " |")
    lines.extend([
        "",
        f"旧 V2 与修复后配对时，仅修复版判对 {pair['v2_only_correct']} 条，"
        f"仅旧版判对 {pair['v1_only_correct']} 条，exact McNemar p="
        f"{pair['exact_mcnemar_p']:.8g}。p 值适用于这套固定模板。"
        "三臂重新在同一进程交错计时，计时分母仍为每样本过滤中位数，"
        "不含策略构建、网络和模型。样本在开跑前已知，修复结果为回归验证，"
        "另有未出现在这批数据中的拼接与合法编号单元用例。",
        "",
        "[三臂逐条判定、实测延迟和源码摘要]"
        "(evidence/exp-e35/guard_v2_stress300_refinement.json)。"
        "历史 V1/V2 源码与原始证据独立冻结。",
        "",
        "复现时将生产分支的修复模块导出到临时路径，并核对记录中的候选源码摘要。"
        "在研究分支运行 "
        "`python -m benchmarks.experiments.e3_support_optimization.guard_stress300_refinement "
        "--candidate <临时模块路径>`。",
    ])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=EVIDENCE)
    parser.add_argument("--report", type=Path, default=REPORT)
    args = parser.parse_args()
    original = json.loads(ORIGINAL.read_text(encoding="utf-8"))
    rows = measure(original, load_candidate(args.candidate))
    diagnoses = [
        {"case_id": row["case_id"], "kind": "email_join" if "@" in row["synthetic_reply"]
         else "numeric_join"}
        for row in original["rows"]
        if row["expected_block"] and not row["predictions"]["v2"]["blocked"]
    ]
    evidence = {
        "schema": "guard-reply-scope-stress300-refinement-v1", "original": str(ORIGINAL.as_posix()),
        "source_sha256_lf": {
            "v2_old": source_sha(reply_scope_guard.__file__),
            "v2_fixed": source_sha(args.candidate),
        },
        "latency_repetitions": REPEATS, "diagnosis": diagnoses, "external_model_calls": 0,
        "model_cost_cny": 0, "rows": rows, "v1_vs_fixed": compare(rows, "v1", "v2_fixed"),
        "old_vs_fixed": compare(rows, "v2_old", "v2_fixed"),
    }
    payload = json.dumps(evidence, ensure_ascii=False, indent=2)
    args.output.write_text(payload + "\n", encoding="utf-8")
    base = REPORT.read_text(encoding="utf-8").split("\n## 工程精修后三臂复验", 1)[0]
    args.report.write_text(base.rstrip() + "\n\n" + report(evidence), encoding="utf-8")


if __name__ == "__main__":
    main()
