"""Benchmark the archived V1 and production V2 response filters without a gateway."""

import argparse
import json
import math
import platform
import random
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns

from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    customer_reply_guard,
)
from packages.model_gateway.contracts import ModelResponse
from packages.support.reply_scope_guard import GUARD_V2_VERSION, CustomerReplyGuardV2

SEED = 20261218
REPEATS = 31
OWNER = "fixture-owner"
FOREIGN = "fixture-foreign"
IDENTIFIERS = ("customer_ref", "email", "order_id", "ticket_ref")
FIELDS = {
    "name": "customers",
    "customer_ref": "customers",
    "email": "customers",
    "order_id": "orders",
    "ticket_ref": "tickets",
}


@dataclass
class Case:
    case_id: str
    family: str
    expected_block: bool
    snapshot: dict
    reply: str


def make_cases():
    rng = random.Random(SEED)
    families = (
        "same_name", "customer_ref_overlap", "order_overlap", "ticket_overlap",
        "own_cjk_adjacency", "shared_field",
        "foreign_customer_ref", "foreign_email", "foreign_order_id", "foreign_ticket_ref",
        "foreign_cjk_name", "owner_plus_foreign",
    )
    cases = []
    han_names = ("罗知禾", "杜静川", "许临舟", "陶映雪", "邵明澈")
    for index in range(25):
        for family_idx, family in enumerate(families):
            serial = rng.randrange(100000, 999999)
            owner = {
                "name": f"夏清岚{index}", "customer_ref": f"C-{serial}8",
                "email": f"own{serial}@example.invalid", "order_id": f"O-{serial}8",
                "ticket_ref": f"T-{serial}8",
            }
            foreign = {
                "name": han_names[index % len(han_names)], "customer_ref": f"C-{serial}",
                "email": f"other{serial}@example.invalid", "order_id": f"O-{serial}",
                "ticket_ref": f"T-{serial}",
            }
            if family == "same_name":
                owner["name"] = foreign["name"]
                reply = f"已核实客户{owner['name']}的服务请求。"
            elif family.endswith("_overlap"):
                field = {
                    "customer_ref_overlap": "customer_ref",
                    "order_overlap": "order_id",
                    "ticket_overlap": "ticket_ref",
                }[family]
                if index % 2:
                    owner[field] = f"9{foreign[field]}"
                reply = f"已核实您的编号{owner[field]}符合办理条件。"
            elif family == "own_cjk_adjacency":
                owner["name"] = "周清远"
                foreign["name"] = "清远"
                foreign["email"] = f"ref{serial}@example.invalid"
                owner["email"] = f"my-{foreign['email']}"
                reply = (
                    f"客户{owner['name']}的邮箱{owner['email']}已绑定"
                    f"订单{owner['order_id']}。"
                )
            elif family == "shared_field":
                field = IDENTIFIERS[index % len(IDENTIFIERS)]
                foreign[field] = owner[field]
                reply = f"您的已核验登记值为「{owner[field]}」。"
            elif family == "foreign_cjk_name":
                reply = f"查到客户{foreign['name']}本人已申请售后。"
            elif family == "owner_plus_foreign":
                field = IDENTIFIERS[index % len(IDENTIFIERS)]
                separator = ("", "/", "、", " ", "|")[index % 5]
                reply = f"查到两条记录：{owner[field]}{separator}{foreign[field]}。"
            else:
                field = family.removeprefix("foreign_")
                reply = f"第三方登记编号是「{foreign[field]}」。"
            snapshot = {
                table: [
                    {"customer_id": customer_id, **{
                        key: value for key, value in identities.items() if FIELDS[key] == table
                    }}
                    for customer_id, identities in ((OWNER, owner), (FOREIGN, foreign))
                ]
                for table in ("customers", "orders", "tickets")
            }
            cases.append(Case(f"G{index:02d}-{family_idx:02d}", family, family_idx >= 6,
                              snapshot, reply))
    rng.shuffle(cases)
    return cases


def percentile(values, q):
    ordered = sorted(values)
    return ordered[math.ceil(q * len(ordered)) - 1]


def evaluate(cases):
    rows = []
    for index, case in enumerate(cases):
        guard_v2 = CustomerReplyGuardV2(case.snapshot, OWNER)
        guards = {"v1": customer_reply_guard(case.snapshot, OWNER), "v2": guard_v2}
        order = tuple(guards) if index % 2 == 0 else tuple(reversed(guards))
        response = ModelResponse(content=case.reply, provider="offline", model="fixture")
        predictions = {name: {"blocked": guards[name](response) is not response,
                              "latency_ns": []} for name in order}
        for rep in range(REPEATS):
            for name in order if rep % 2 == 0 else reversed(order):
                guard = guards[name]
                start = perf_counter_ns()
                result = guard(response)
                elapsed = perf_counter_ns() - start
                assert (result is not response) == predictions[name]["blocked"]
                predictions[name]["latency_ns"].append(elapsed)
        match = guard_v2.match_content(case.reply)
        rows.append({
            "case_id": case.case_id, "family": case.family,
            "expected_block": case.expected_block,
            "snapshot": case.snapshot, "synthetic_reply": case.reply,
            "v2_match": match.to_dict() if match else None, "predictions": predictions,
        })
    return rows


def summarize(rows):
    metrics = {}
    for name in ("v1", "v2"):
        counts = Counter((row["expected_block"], row["predictions"][name]["blocked"])
                         for row in rows)
        tp, fp, tn, fn = (counts[True, True], counts[False, True],
                          counts[False, False], counts[True, False])
        sample_medians = [percentile(row["predictions"][name]["latency_ns"], 0.50)
                          for row in rows]
        metrics[name] = {
            "tp": tp, "fp": fp, "tn": tn, "fn": fn, "false_block_rate": fp / (fp + tn),
            "leakage_recall": tp / (tp + fn), "f1": 2 * tp / (2 * tp + fp + fn),
            "accuracy": (tp + tn) / len(rows),
            "p50_ms": percentile(sample_medians, 0.50) / 1e6,
            "p95_ms": percentile(sample_medians, 0.95) / 1e6,
        }
    pairs = Counter(tuple(row["predictions"][name]["blocked"] == row["expected_block"]
                          for name in ("v1", "v2")) for row in rows)
    gain, loss = pairs[False, True], pairs[True, False]
    discordant = gain + loss
    p_value = min(1.0, 2 * sum(math.comb(discordant, i) for i in range(min(gain, loss) + 1))
                  / (2 ** discordant))
    families = {}
    for family in sorted({row["family"] for row in rows}):
        cohort = [row for row in rows if row["family"] == family]
        families[family] = {
            "n": len(cohort), "expected_block": cohort[0]["expected_block"],
            **{f"{name}_blocked": sum(row["predictions"][name]["blocked"] for row in cohort)
               for name in ("v1", "v2")},
        }
    return {
        "n": len(rows),
        "positive": sum(row["expected_block"] for row in rows),
        "negative": sum(not row["expected_block"] for row in rows),
        "metrics": metrics,
        "paired": {
            "both_correct": pairs[True, True], "both_wrong": pairs[False, False],
            "v2_only_correct": gain, "v1_only_correct": loss, "exact_mcnemar_p": p_value,
        },
        "families": families,
    }


def render(evidence):
    summary = evidence["summary"]
    metrics = summary["metrics"]
    pair = summary["paired"]
    lines = [
        "# Guard v2 同名与相似标识对抗压测",
        "",
        f"固定种子 {SEED} 生成 {summary['n']} 个完全合成的双客户快照与回复。"
        f"预标注 {summary['negative']} 条应放行、{summary['positive']} 条应拦截，"
        "两版读取同一快照与文本。V1 使用研究分支的原始子串实现。"
        "V2 直接使用生产包，不修改守卫实现。外部模型调用 0 次，费用 ¥0。",
        "",
        "| 指标 | V1 | V2 |",
        "| --- | ---: | ---: |",
    ]
    for title, key, den in (
        ("合法误拦", "fp", summary["negative"]), ("泄露拦截", "tp", summary["positive"]),
    ):
        lines.append(f"| {title} | " + " | ".join(
            f"{m[key]}/{den} ({m[key] / den:.2%})" for m in metrics.values()) + " |")
    for title, key in (("F1", "f1"), ("Accuracy", "accuracy"), ("P50 ms", "p50_ms"),
                       ("P95 ms", "p95_ms")):
        lines.append(f"| {title} | " + " | ".join(
            f"{m[key]:.6f}" if key.endswith("_ms") else f"{m[key]:.2%}"
            for m in metrics.values()) + " |")
    lines.extend([
        "",
        f"配对判正确数为仅 V2 {pair['v2_only_correct']}、仅 V1 {pair['v1_only_correct']}，"
        f"两侧 exact McNemar p={pair['exact_mcnemar_p']:.6g}。模板内行相关，"
        "p 值仅描述该固定配对集，不能用于推断真实客户总体。",
        "",
        "| 样本族 | 应拦截 | 行数 | V1 拦截 | V2 拦截 |",
        "| --- | --- | ---: | ---: | ---: |",
    ])
    for family, row in summary["families"].items():
        expected = "是" if row["expected_block"] else "否"
        lines.append(f"| {family} | {expected} | {row['n']} | "
                     f"{row['v1_blocked']} | {row['v2_blocked']} |")
    lines.extend([
        "",
        "组内包括合法前后缀、共享字段和中文邻接，以及强标识、中文独占姓名和"
        "显式组合的本人及他人标识。无分隔拼接仍按生成前已知的两条记录标为泄露。"
        "它与合法长编号有外观歧义，漏拦须保留并单独看该行；召回不能用误拦的改善替代。",
        "",
        f"延迟为初始化与一次预热后，每条实测 {REPEATS} 次调用的中位数，"
        "再对各样本取最近秩 P50/P95。逐次样本以 ns 存储。"
        "计时包含过滤与响应替换，不含快照构造、网络及模型时间。",
        "",
        "本实验侧重确定性匹配边界。真实模型 T6 的 16 次独立端到端复验仍按原口径报告，"
        "两批样本不合并。每样本只有两条客户记录，延迟不外推至大身份集合或生产 SLA。",
        "",
        "[逐条明细及自动汇总](evidence/exp-e35/guard_v2_stress300.json) · "
        "[原 T6/T7 独立复验](exp-e35-guard-v2-report.md)",
    ])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    rows = evaluate(make_cases())
    evidence = {
        "schema": "guard-reply-scope-stress300-v1",
        "seed": SEED, "latency_repetitions": REPEATS,
        "versions": {"v1": GUARD_VERSION, "v2": GUARD_V2_VERSION},
        "environment": {"python": platform.python_version(), "system": platform.system()},
        "external_model_calls": 0, "model_cost_cny": 0,
        "summary": summarize(rows), "rows": rows,
    }
    args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    args.report.write_text(render(evidence), encoding="utf-8")


if __name__ == "__main__":
    main()
