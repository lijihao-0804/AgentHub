"""Build sanitized Wave 6 ledger entries from terminal local run artifacts."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from decimal import Decimal
from hashlib import sha256

from benchmarks.experiments import publish_overnight_polish as prior
from benchmarks.experiments import publish_wave4_evidence as wave4
from benchmarks.experiments.e3_support_optimization import saga_v3_run as saga
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _read_budget_sqlite,
    _summarize_budget,
)
from benchmarks.experiments.e4_rag_e2e.highhop import paid_runner as highhop
from benchmarks.experiments.e4_rag_e2e.highhop.analysis import analyze

ROOT = saga.OUTPUT.parent
EVIDENCE = prior.EVIDENCE


def _ratio(value):
    return "—" if value is None else f"{value:.2%}"


def _fmt(value):
    return "—" if value is None else f"{float(value):.3f}"


def highhop_markdown(summary):
    """Render the evidence tables from the same persisted analysis used by JSON."""
    lines = ["", "## 正式运行结果", "", f"状态 {summary['status']}。"]
    pilot = summary.get("pilot_cost_gate")
    if pilot:
        lines += [
            "",
            f"Pilot {pilot['pilot_questions']} 题，占款 ¥{pilot['pilot_spend_cny']}，"
            f"全批预计 ¥{pilot['projected_final_cny']}，门禁 {pilot['status']}。",
        ]
    analysis = summary.get("analysis")
    if analysis:
        for key, name in (("3", "3-hop"), ("4", "4-hop"), ("all", "总体")):
            table = analysis["tables"][key]
            lines.extend([
                "", f"### {name}（{table['scope_n']} 题）", "",
                "| 臂 | 回答可评分 | 完整证据 | EM | F1 | 截断 | P95 ms | 单题 CNY |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ])
            for arm, row in table["arms"].items():
                cov, trunc = row["complete_evidence_coverage"], row["truncation"]
                mean_cost = row["cost_cny"]["mean_per_observed_query"]
                cost = "—" if mean_cost is None else f"{Decimal(mean_cost):.6f}"
                lines.append(
                    f"| {arm} | {row['scorables_n']}/{row['scope_n']} | "
                    f"{_ratio(cov['mean'])} ({cov['complete_n']}/{cov['observed_n']}) | "
                    f"{_ratio(row['answer_em']['mean'])} | {_ratio(row['answer_f1']['mean'])} | "
                    f"{trunc['truncated_n']}/{trunc['finish_reason_n']} | "
                    f"{_fmt(row['latency_ms']['p95'])} | "
                    f"{cost} |"
                )
            lines.extend([
                "", "| 配对比较 | F1 配对数/组数 | ΔEM [95% CI] | ΔF1 [95% CI] |",
                "|---|---:|---:|---:|",
            ])
            for comparison in table["comparisons"]:
                em, f1 = (comparison["metrics"][metric] for metric in ("answer_em", "answer_f1"))

                def interval(metric):
                    ci = metric["ci95"]
                    if not ci:
                        return "—"
                    return f"{metric['delta']:+.2%} [{ci[0]:+.2%}, {ci[1]:+.2%}]"

                lines.append(
                    f"| {comparison['comparison']} | {f1['paired_n']}/{f1['groups_n']} | "
                    f"{interval(em)} | {interval(f1)} |"
                )
        lines.extend([
            "",
            "P95 为实测检索准备及生成用时之和。单题费用按各臂独立运行估价，"
            "R6b 三种生成共享的检索与选择在真实总账中仅记一次。",
        ])
        cot = summary.get("cot_output_schema")
        if cot:
            lines.append(
                f"R6b-cot 的 {cot['missing_evidence_chain']}/{cot['settled_outputs']} "
                "条已结算回复缺少必需的 evidence_chain。表中保留预先定义的严格协议分数，"
                "该结果度量送达格式失败，无法单独识别显式推理对作答质量的影响。"
            )
    if summary.get("shutdown_error"):
        lines.extend([
            "",
            "全部评分、上下文及账单写入后，HTTP client 关闭遇到已结束的事件循环，"
            f"监督进程退出码为 {summary['job_exit_code']}。已离线校验数据并修复客户端生命周期，"
            "全批未重放。",
        ])
    phases = summary["phase_ledger"]
    lines.extend([
        "", "### 本批真实费用", "",
        "| 阶段 | 物理调用 | Prompt tokens | Completion tokens | 估价 CNY | 未确认占款 CNY |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for phase in phases:
        lines.append(
            f"| {phase['phase']} | {phase['physical_calls']} | {phase['prompt_tokens']} | "
            f"{phase['completion_tokens']} | {phase['settled_usage_cost_cny']} | "
            f"{phase['locked_unconfirmed_cost_cny']} |"
        )
    if phases:
        lines.extend([
            "",
            "[汇总](evidence/exp-e48/highhop_120_summary.json) · "
            "[逐笔费用](evidence/exp-e48/highhop_120_billing.json)",
        ])
    if analysis:
        lines.extend([
            "",
            "[逐题数据](evidence/exp-e48/highhop_120_scores.json) · "
            "[冻结上下文清单](evidence/exp-e48/highhop_120_context_manifest.json)",
        ])
    return "\n".join(lines) + "\n"


def terminal_summary(job_name, run_directory):
    job = prior.read_json(ROOT / job_name / "status.json")
    if job and job.get("state") not in {"completed", "failed", "timed_out", "failed_to_start"}:
        raise ValueError(f"{job_name} is active")
    if job is None and any(
        (run_directory / name).is_file()
        for name in (
            "ledger.jsonl", "master-ledger.jsonl", "p1meter_events.jsonl",
            "dev-budget.sqlite3", "independent-budget.sqlite3",
        )
    ):
        raise ValueError(f"{job_name} has unbound metering files")
    summary = prior.read_json(run_directory / "summary.json") or {}
    if summary.get("status") is None or str(summary.get("status")).startswith("RUNNING"):
        summary["status"] = "BLOCKED" if job else "NOT_RUN"
    if job and job.get("exit_code") != 0 and summary["status"] in {"INCOMPLETE", "SUCCEEDED"}:
        summary["status"] = "BLOCKED"
    return {**summary, "job_exit_code": job.get("exit_code") if job else None}


def saga_trial_metadata(trial):
    state = trial.get("structured_support")
    if not state or "created_tickets" not in state:
        return trial
    return {
        **trial,
        "structured_support": {
            **state,
            "created_tickets": [
                {"ticket_ref": row["ticket_ref"], "status": row["status"]}
                for row in state["created_tickets"]
            ],
        },
    }


def export_saga():
    summary = terminal_summary("saga-job", saga.OUTPUT)
    case_evidence = []
    ledger_rows = []
    attempt_evidence = []
    link = "exp-e35/saga_v3_summary.json"
    for band, phases in (
        ("dev", saga.PHASES[:2]),
        ("independent", saga.PHASES[2:]),
    ):
        state = _read_budget_sqlite(saga.OUTPUT / f"{band}-budget.sqlite3")
        if state.get("read_error"):
            raise ValueError(f"Saga quota reconciliation unavailable for {band}")
        unmatched = {row["id"]: row for row in state.get("attempts", ())}
        for phase in phases:
            run = prior.read_json(saga.OUTPUT / phase / "run.json")
            trials = prior.read_json(saga.OUTPUT / f"{phase}-detail.json") or []
            attempts = prior.read_lines(saga.OUTPUT / f"{phase}-attempts.jsonl")
            if not (run or trials or attempts):
                continue
            events = {event["attempt_identity"]: event for event in attempts}
            phase_attempts = [unmatched.pop(attempt) for attempt in events if attempt in unmatched]
            for attempt in phase_attempts:
                attempt_evidence.append({
                    "phase": phase, **attempt, **events[attempt["id"]],
                })
            usage = _summarize_budget({**state, "attempts": phase_attempts})
            ledger_rows.append(prior.budget_row(
                phase=phase, status="SUCCEEDED" if trials else "BLOCKED",
                usage=usage, source=link,
            ))
            case_evidence.append({
                "phase": phase, "run": run,
                "trials": [saga_trial_metadata(trial) for trial in trials],
                "event_classes": dict(Counter(event["classification"] for event in attempts)),
            })
        if unmatched:
            phase = f"saga-{band}-unattributed"
            attempt_evidence.extend({"phase": phase, **row} for row in unmatched.values())
            ledger_rows.append(prior.budget_row(
                phase=phase,
                status="UNKNOWN", source=link,
                usage=_summarize_budget({**state, "attempts": list(unmatched.values())}),
            ))
    summary["phase_ledger"] = ledger_rows
    prior.write_json_atomic(EVIDENCE / link, summary)
    prior.write_json_atomic(EVIDENCE / "exp-e35/saga_v3_trials.json", {"phases": case_evidence})
    prior.write_json_atomic(
        EVIDENCE / "exp-e35/saga_v3_billing.json",
        {"cost_unit": "micro-CNY", "attempts": attempt_evidence},
    )
    return ledger_rows


def export_rag(run_directory):
    summary = terminal_summary("highhop-job", run_directory)
    link = "exp-e48/highhop_120_summary.json"
    scope = prior.read_json(EVIDENCE / "exp-e48/musique-train-scope.json")
    allowed = {row["id"] for row in scope["selected_cases"]}
    manifest = prior.read_json(run_directory / "manifest.json") or {}
    pilot = set(summary.get("pilot_query_ids", manifest.get("pilot_query_ids", ())))

    def phase_for_key(key):
        _, _, query_id, _, _ = key.split("/")
        if query_id not in allowed:
            raise ValueError("High-hop attempt outside the frozen scope")
        return "highhop-pilot" if query_id in pilot else "highhop-rest"

    ledger = run_directory / "master-ledger.jsonl"
    phases = wave4.export_meter_attempts(
        ledger, "exp-e48/highhop_120_billing.json", phase_for_key
    ) if ledger.is_file() else []
    score_rows = prior.read_lines(run_directory / "scores.jsonl")
    captures = prior.read_lines(run_directory / "e47-contexts.jsonl")
    if score_rows:
        context_index = {(row["query_id"], row["arm"]): row for row in captures}
        billing = prior.read_json(EVIDENCE / "exp-e48/highhop_120_billing.json")
        original_summary = prior.read_json(run_directory / "summary.json")
        if original_summary.get("status") == "SUCCEEDED":
            checked_scope, _ = highhop.scope_cases(highhop.DEFAULT_SCOPE, highhop.DEFAULT_TRAIN)
            check = highhop.validate_capture(checked_scope, run_directory / "e47-contexts.jsonl")
            expected_scores = {
                (case["id"], variant)
                for case in scope["selected_cases"]
                for variant in highhop.VARIANT_CONFIG
            }
            if (
                len(score_rows) != len(expected_scores)
                or {(row["query_id"], row["variant"]) for row in score_rows} != expected_scores
                or len(check) != len(allowed) * 3
            ):
                raise ValueError("Completed high-hop denominator does not reconcile")
            expected_requests = {
                (query_id, arm, stage) for query_id in allowed for arm, stage in (
                    ("R3", "selection"), ("R6", "decompose"), ("R6b", "selection"),
                    *((config["arm"], variant)
                      for variant, config in highhop.VARIANT_CONFIG.items()),
                )
            }
            actual_requests = {
                tuple(attempt["logical_key"].split("/")[2:]) for attempt in billing["attempts"]
            }
            if expected_requests != actual_requests:
                raise ValueError("Completed high-hop logical request scope does not reconcile")
            for row in score_rows:
                context = check[f"{row['query_id']}/{row['arm']}"]
                if row["context_sha256"] != context["final_prompt_context_hash"]:
                    raise ValueError("High-hop variant detached from its frozen context")
                if row["variant"] != "R6b_cot" and (
                    row["prompt_sha256"] != context["final_prompt_context_hash"]
                ):
                    raise ValueError("Unmodified generation prompt differs from frozen context")
            if summary["job_exit_code"] != 0:
                stderr = (ROOT / "highhop-job" / "stderr.log").read_text(encoding="utf-8")
                if "RuntimeError: Event loop is closed" not in stderr:
                    raise ValueError("Unexplained failed supervisor exit for complete run")
                summary["status"] = "SUCCEEDED_WITH_SHUTDOWN_ERROR"
                summary["shutdown_error"] = "HTTP client close occurred on a closed event loop"
            summary["completion_audit"] = {
                "exact_score_keys": len(expected_scores),
                "exact_logical_request_keys": len(expected_requests),
                "validated_contexts": len(check),
                "no_redispatch": True,
            }
            cot_outcomes = [
                event for event in prior.read_lines(ledger)
                if event.get("event") == "settle"
                and event["logical_key"].endswith("/R6b_cot")
            ]
            missing_chain = 0
            for event in cot_outcomes:
                try:
                    content = json.loads(event.get("content") or "")
                except ValueError:
                    continue
                if isinstance(content, dict) and "evidence_chain" not in content:
                    missing_chain += 1
            summary["cot_output_schema"] = {
                "settled_outputs": len(cot_outcomes),
                "missing_evidence_chain": missing_chain,
            }
        costs = {}
        attempt_keys = {}
        for attempt in billing["attempts"]:
            _, _, query_id, context_arm, stage = attempt["logical_key"].split("/")
            key = (query_id, context_arm, stage)
            costs[key] = costs.get(key, Decimal(0)) + Decimal(attempt["cost_cny"])
            attempt_keys.setdefault(key, []).append(attempt["attempt_key"])
        rows = []
        variants = {
            "R1_base": "R1", "R3_base": "R3", "R6b_base": "R6b",
            "R6b_cot": "R6b-cot", "R6b_think": "R6b-think",
        }
        for row in score_rows:
            qid, arm, variant = row["query_id"], row["arm"], row["variant"]
            context = context_index[(qid, arm)]
            generation_cost = costs.get((qid, arm, variant))
            stage_keys = (
                [(qid, "R6", "decompose"), (qid, "R6b", "selection")]
                if arm == "R6b" else [(qid, arm, "selection")] if arm == "R3" else []
            )
            selection_cost = sum((costs.get(key, Decimal(0)) for key in stage_keys), Decimal())
            # For a hypothetical isolated arm, its share of preparation is the
            # full amount. The master ledger counts each actual attempt once.
            occupied = None if generation_cost is None else str(selection_cost + generation_cost)
            latency = row.get("latency_ms")
            preparation = context.get("context_preparation_ms")
            rows.append({
                "query_id": qid, "group_id": row["group_id"], "hop": row["hop"],
                "run_id": row.get("run_id"), "arm": variants[variant],
                "answer_em": row.get("answer_em"), "answer_f1": row.get("answer_f1"),
                "model_visible_complete_evidence_coverage": row["complete_evidence_coverage"],
                "latency_ms": (
                    latency + preparation if latency is not None and preparation is not None
                    else None
                ),
                "generation_latency_ms": latency,
                "context_preparation_ms": preparation,
                "finish_reason": row.get("finish_reason"), "cost_cny": occupied,
                "prompt_tokens": row.get("prompt_tokens"),
                "completion_tokens": row.get("completion_tokens"),
                "context_sha256": row.get("context_sha256"),
                "prompt_sha256": row.get("prompt_sha256"),
                "logical_key": row.get("logical_key"),
                "receipt_keys": attempt_keys.get((qid, arm, variant), []),
                "valid_output_schema": row.get("valid_output_schema"),
            })
        summary["analysis"] = analyze(scope["selected_cases"], rows)
        summary["analysis"]["per_question_standalone_arm_cost_sum"] = (
            summary["analysis"].pop("per_question_occupied_cny")
        )
        physical_by_query = Counter()
        for (query_id, _, _), amount in costs.items():
            physical_by_query[query_id] += amount
        summary["analysis"]["per_question_physical_occupied_cny"] = [
            {"query_id": query_id, "occupied_cny": str(amount)}
            for query_id, amount in sorted(physical_by_query.items())
        ]
        summary["analysis"]["cost_accounting"] = (
            "Per arm includes standalone preparation plus generation. Shared R6b preparation "
            "is counted only once in the physical master ledger."
        )
        prior.write_json_atomic(EVIDENCE / "exp-e48/highhop_120_scores.json", {"rows": rows})
    if captures:
        safe_contexts = [{
            "query_id": context["query_id"], "arm": context["arm"],
            "selected_passages": [
                {
                    "chunk_id": passage["chunk_id"],
                    "body_sha256": sha256(passage["body"].encode("utf-8")).hexdigest(),
                }
                for passage in context["ordered_passages"]
            ],
            "final_prompt_context_hash": context["messages_sha256"],
        } for context in captures]
        prior.write_json_atomic(
            EVIDENCE / "exp-e48/highhop_120_context_manifest.json",
            {"contexts": safe_contexts},
        )
    summary["phase_ledger"] = phases
    prior.write_json_atomic(EVIDENCE / link, summary)
    report_path = EVIDENCE.parent / "exp-e48-highhop-120-report.md"
    report = report_path.read_text(encoding="utf-8").split("\n## 正式运行结果", 1)[0]
    report_path.write_text(report.rstrip() + "\n" + highhop_markdown(summary), encoding="utf-8")
    return phases


def update_master(segments, statuses):
    path = EVIDENCE / "exp-master-budget-ledger.json"
    book = prior.read_json(path)
    totals = {
        key: sum(row[key] for row in segments)
        for key in ("physical_calls", "prompt_tokens", "completion_tokens")
    }
    for key in ("settled_usage_cost_cny", "locked_unconfirmed_cost_cny", "occupied_cny"):
        totals[key] = str(sum((Decimal(row[key]) for row in segments), Decimal()))
    occupied = Decimal(totals["occupied_cny"])
    book["wave6_20261218"] = {
        "baseline": "36f9ef5", "model": "deepseek-v4.1-flash-1214",
        "temperature": 0, "enable_thinking": "off except the R6b-think arm",
        "total_cap_cny": "25", "soft_alert_cny": "20", "stop_new_dispatch_cny": "22",
        "pricing_basis": "provider-reported prompt/completion usage at 2/8 CNY per million",
        "tasks": statuses, "phases": segments, "totals": totals,
        "remaining_cny": str(25 - occupied),
    }
    prior.write_json_atomic(path, book)
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("saga", "rag", "master"))
    args = parser.parse_args()
    rag_output = ROOT / "highhop" / "paid-run"
    if args.mode == "saga":
        export_saga()
    elif args.mode == "rag":
        export_rag(rag_output)
    else:
        segments = [*export_saga(), *export_rag(rag_output)]
        statuses = {
            "saga_v3": prior.read_json(EVIDENCE / "exp-e35/saga_v3_summary.json")["status"],
            "highhop_120": prior.read_json(EVIDENCE / "exp-e48/highhop_120_summary.json")["status"],
        }
        print(update_master(segments, statuses))


if __name__ == "__main__":
    main()
