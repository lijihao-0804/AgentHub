"""Recompute and export content-free E4.7 R6 evidence without provider calls."""

from __future__ import annotations

import argparse
import json
import textwrap
from pathlib import Path
from typing import Any

from benchmarks.experiments.e4_rag_e2e import p1_07_control as control
from benchmarks.experiments.e4_rag_e2e import p1_07_per_hop_rerank as r6

ROOT = control.ROOT
DEFAULT_RUN = ROOT / ".scratch/wave4-task2/r6-run"
DEFAULT_POOL = ROOT / ".scratch/wave4-task2/r6-baseline-pool-provenance-v2.json"
DEFAULT_JOB_STATUS = ROOT / ".scratch/wave4-20261218/r6-job/status.json"
DEFAULT_EVIDENCE = ROOT / "docs/reviews/evidence/exp-e47"
REPORT = ROOT / "docs/reviews/exp-e47-per-hop-rerank-report.md"
REPORT_MARKER = "<!-- E4.7 R6 FORMAL RESULTS: BEGIN -->"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _safe_repo_path(value: str) -> str:
    path = Path(value)
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return path.name


def sanitize_manifest(value: Any, *, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {name: sanitize_manifest(item, key=name) for name, item in value.items()}
    if isinstance(value, list):
        return [sanitize_manifest(item, key=key) for item in value]
    if isinstance(value, str) and key in {
        "scope_path",
        "source_path",
        "fresh_exposure_marker",
        "path",
    }:
        return _safe_repo_path(value)
    return value


def _format_rate(value: Any, ci: Any) -> str:
    if value is None:
        return "—"
    text = f"{100 * float(value):.1f}%"
    if ci is not None:
        text += f" [{100 * float(ci[0]):.1f}, {100 * float(ci[1]):.1f}]"
    return text


def _format_ms(value: Any, ci: Any) -> str:
    if value is None:
        return "—"
    text = f"{float(value):.0f}"
    if ci is not None:
        text += f" [{float(ci[0]):.0f}, {float(ci[1]):.0f}]"
    return text


def _format_cost(value: Any, ci: Any) -> str:
    if value is None:
        return "—"
    text = f"¥{float(value):.5f}"
    if ci is not None:
        text += f" [¥{float(ci[0]):.5f}, ¥{float(ci[1]):.5f}]"
    return text


def _metric_table(label: str, result: dict[str, Any]) -> str:
    lines = [
        f"### {label}",
        "",
        (
            "| Arm (n) | F1, 95% CI | EM, 95% CI | Visible recall, 95% CI | "
            "Raw pool recall, 95% CI | Fused shortlist recall, 95% CI | "
            "Model-visible complete evidence | Standalone P95 ms, 95% CI | "
            "Whole-case P95 ms, 95% CI | Allocated cost/question, 95% CI | "
            "Shared decompose cost/question |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, metrics in result["arms"].items():
        lines.append(
            (
                "| {arm} ({n}) | {f1} | {em} | {visible} | {pool} | {shortlist} | "
                "{complete} | {p95} | {whole} | {cost} | {shared} |"
            ).format(
                arm=arm,
                n=metrics["trials"],
                f1=_format_rate(metrics["mean_f1"], metrics["mean_f1_ci_95"]),
                em=_format_rate(metrics["mean_em"], metrics["mean_em_ci_95"]),
                visible=_format_rate(
                    metrics["visible_evidence_recall"],
                    metrics["visible_evidence_recall_ci_95"],
                ),
                pool=_format_rate(
                    metrics["raw_common_candidate_pool_evidence_recall"],
                    metrics["raw_common_candidate_pool_evidence_recall_ci_95"],
                ),
                shortlist=_format_rate(
                    metrics["fused_shortlist_evidence_recall"],
                    metrics["fused_shortlist_evidence_recall_ci_95"],
                ),
                complete=_format_rate(
                    metrics["model_visible_complete_evidence_coverage"],
                    metrics["model_visible_complete_evidence_coverage_ci_95"],
                ),
                p95=_format_ms(
                    metrics["p95_standalone_latency_ms"],
                    metrics["p95_standalone_latency_ci_95_ms"],
                ),
                whole=_format_ms(
                    metrics["p95_whole_case_wall_ms"],
                    metrics["p95_whole_case_wall_ci_95_ms"],
                ),
                cost=_format_cost(
                    metrics["allocated_mean_cost_cny"],
                    metrics["allocated_mean_cost_ci_95_cny"],
                ),
                shared=(
                    f"¥{metrics['shared_decomposition_cost_mean_cny']:.5f}"
                    if metrics["shared_decomposition_cost_mean_cny"] is not None
                    else "—"
                ),
            )
        )
    lines.append("")
    for arm, metrics in result["arms"].items():
        sources = metrics["raw_common_candidate_pool_metric_sources"]
        if sources or metrics["raw_common_candidate_pool_metric_missing"]:
            lines.append(
                f"- {arm} raw-pool recall source counts: `{json.dumps(sources, sort_keys=True)}`; "
                f"missing `{metrics['raw_common_candidate_pool_metric_missing']}`."
            )
    return "\n".join(lines)


def _report_section(
    *,
    original: dict[str, Any],
    recomputed: dict[str, Any],
    scope: dict[str, Any],
    evidence_paths: list[str],
) -> str:
    lines = [
        REPORT_MARKER,
        "## R6 正式确认：拆题后逐跳重排（离线重算）",
        "",
        textwrap.fill(
            f"正式 run `{original['run_id']}` 状态为 **{original['status']}**；"
            "本报告只使用已保存的逐题记录和冻结 E4.6 基线离线重算，没有新增模型调用。"
            "原 runner summary 保持原样，校正分析写入单独的 evidence `summary.json`。",
            width=96,
        ),
        "",
        textwrap.fill(
            f"账本来自原 run summary：{original['budget']['physical_attempts_settled']} "
            f"次已结算调用，prompt/completion tokens "
            f"{original['budget']['prompt_tokens']}/{original['budget']['completion_tokens']}，"
            f"占用 ¥{original['budget']['occupied_cny']}。逐项费用明细由主控 exporter 单独导出。",
            width=96,
        ),
        "",
        textwrap.fill(
            f"历史诊断集 `{len(scope['historical_diagnosis']['query_ids'])}` 题，hop 分布 "
            f"`{json.dumps(scope['historical_diagnosis']['by_hop'], sort_keys=True)}`；"
            f"新独立确认集 `{len(scope['fresh_confirmation']['query_ids'])}` 题，hop 分布 "
            f"`{json.dumps(scope['fresh_confirmation']['by_hop'], sort_keys=True)}`。"
            "独立集全部是 2-hop，因此仅支持 2-hop 的样本外确认，不据此声称 3/4-hop 泛化。",
            width=96,
        ),
        "",
        textwrap.fill(
            "所有均值和 P95 的区间均为按支持段落连通组进行的 95% cluster bootstrap "
            "percentile CI。raw pool 对历史 E4.6 行明确映射其已保存的 `pool_evidence_recall` / "
            "`pool_complete_evidence`；映射受 60 题、420/420 检查通过的 pool provenance 支持。"
            "缺失的 fused-shortlist 指标保留为 `null`，不从可见证据覆盖倒推。",
            width=96,
        ),
        "",
        textwrap.fill(
            "R6a/R6b 拆题与逐跳 GPU 排序为共享阶段。逐臂成本按共享拆题费用各分摊一半；"
            "物理账单只计一次。R6b standalone P95 使用逐题实测且补回共用拆题/排序预处理时长；"
            "whole-case P95 是原始整题计时，覆盖配对运行过程。",
            width=96,
        ),
        "",
        _metric_table(
            "历史诊断总体（E4.6 同批 3/4-hop）", recomputed["historical_diagnosis"]["overall"]
        ),
    ]
    for hop in (3, 4):
        bucket = recomputed["historical_diagnosis"]["by_hop"].get(str(hop))
        if bucket:
            lines.extend(["", _metric_table(f"历史诊断 {hop}-hop", bucket)])
    lines.extend(
        ["", _metric_table("全新独立确认（仅 2-hop）", recomputed["fresh_confirmation"]["overall"])]
    )
    lines.extend(
        [
            "",
            "#### 配对 F1 差异（R6 对照臂）",
            "",
            "| Cohort | Pair | Δ F1 | Group bootstrap 95% CI | Pairs | Support groups |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for cohort, data in recomputed.items():
        for pair, result in data["overall"]["paired_f1"].items():
            ci = result.get("cluster_bootstrap_95_ci")
            ci_text = f"[{ci[0]:.4f}, {ci[1]:.4f}]" if ci else "—"
            lines.append(
                f"| {cohort} | {pair} | {result['delta']:.4f} | {ci_text} | "
                f"{result['pairs']} | {result['source_groups']} |"
            )
    lines.extend(["", "#### 证据文件", ""])
    lines.extend(f"- `{path}`" for path in evidence_paths)
    lines.extend(["", "<!-- E4.7 R6 FORMAL RESULTS: END -->"])
    return "\n".join(lines) + "\n"


def export_r6_evidence(
    run_directory: Path = DEFAULT_RUN,
    *,
    pool_path: Path = DEFAULT_POOL,
    job_status_path: Path = DEFAULT_JOB_STATUS,
    evidence_directory: Path = DEFAULT_EVIDENCE,
    report_path: Path = REPORT,
) -> dict[str, Any]:
    run_directory = run_directory.resolve()
    original = _read_json(run_directory / "summary.json")
    manifest = _read_json(run_directory / "manifest.json")
    scope = _read_json(run_directory / "frozen_scope.json")
    pool = _read_json(pool_path)
    if original.get("status") != "SUCCEEDED":
        raise ValueError("R6 run summary is not terminal SUCCEEDED")
    if manifest.get("run_id") != original.get("run_id"):
        raise ValueError("R6 manifest and runner summary run IDs differ")
    if control.scope_builder.e45.canonical_sha256(scope) != manifest.get("scope_sha256"):
        raise ValueError("R6 frozen scope does not match its manifest")
    if (
        pool.get("status") != "VERIFIED"
        or pool.get("baseline_run_id") != manifest["historical_baseline"]["run_id"]
        or pool.get("checks_passed") != pool.get("checks_total")
        or pool.get("query_count") != len(scope["historical_diagnosis"]["query_ids"])
        or control.sha256_file(pool_path) != manifest["historical_pool_provenance"]["sha256"]
    ):
        raise ValueError("verified historical pool provenance does not match the frozen manifest")
    budget = original.get("budget", {})
    job = _read_json(job_status_path)
    if job.get("state") != "completed" or job.get("exit_code") != 0:
        raise ValueError("R6 durable job did not terminate successfully")
    actual_budget = control.ledger_accounting(
        control._read_jsonl(run_directory / r6.METER_EVENT_FILENAME)
    )
    if actual_budget != budget:
        raise ValueError("terminal R6 run summary does not reconcile with physical attempt ledger")

    trial_rows: dict[str, list[dict[str, Any]]] = {}
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        rows = control._read_jsonl(run_directory / f"trials-{cohort}.jsonl")
        expected_ids = set(scope[cohort]["query_ids"])
        expected_arms = set(r6.R6_ARMS if cohort == "historical_diagnosis" else r6.FRESH_ARMS)
        identities = {(row.get("query_id"), row.get("arm")) for row in rows}
        if len(identities) != len(rows):
            raise ValueError(f"duplicate question-arm rows in {cohort}")
        if {row.get("query_id") for row in rows} != expected_ids:
            raise ValueError(f"saved trials do not cover the frozen {cohort} scope")
        if {row.get("arm") for row in rows} != expected_arms:
            raise ValueError(f"saved trials do not cover the planned arms in {cohort}")
        forbidden = {"content", "raw_reply", "prompt", "messages", "completion"}
        safe_rows = [
            control.content_free_trial(row | {"run_id": original["run_id"], "cohort": cohort})
            for row in rows
        ]
        if any(forbidden.intersection(row) for row in safe_rows):
            raise ValueError("content-bearing fields were found in a trial export")
        trial_rows[cohort] = safe_rows

    baseline_rows = r6.load_historical_baselines(
        control.BASELINE_SCORES, scope["historical_diagnosis"]["query_ids"]
    )
    if len(baseline_rows) != 180:
        raise ValueError("frozen E4.6 baseline rows do not cover 60 questions x 3 arms")
    historical = r6._merge_comparisons(trial_rows["historical_diagnosis"], baseline_rows)
    recomputed = {
        "historical_diagnosis": r6.summarize(historical),
        "fresh_confirmation": r6.summarize(trial_rows["fresh_confirmation"]),
    }
    original_summary_path = run_directory / "summary.json"
    original_path_relative = original_summary_path.relative_to(ROOT).as_posix()
    corrected = {
        "schema": "e47-r6-corrected-offline-summary-v1",
        "status": "SUCCEEDED",
        "run_id": original["run_id"],
        "job_exit_code": job["exit_code"],
        "job_exit_code_source": _safe_repo_path(str(job_status_path.resolve())),
        "runner_summary_provenance": {
            "path": original_path_relative,
            "sha256": control.sha256_file(original_summary_path),
            "status": original["status"],
        },
        "original_runner_results_preserved": original.get("results"),
        "recomputed_results": recomputed,
        "run_budget_provenance": budget,
        "billing_export": (
            "owned by main closeout exporter; phase_ledger will be appended separately"
        ),
        "recomputation_sources": {
            "historical_trials": (
                f"{run_directory.relative_to(ROOT).as_posix()}/trials-historical_diagnosis.jsonl"
            ),
            "fresh_trials": (
                f"{run_directory.relative_to(ROOT).as_posix()}/trials-fresh_confirmation.jsonl"
            ),
            "frozen_prior_baseline": (
                "docs/reviews/evidence/exp-e46/historical_diagnosis_scores.json"
            ),
            "pool_provenance": _safe_repo_path(str(pool_path.resolve())),
            "bootstrap": {
                "method": "support_overlap_group_cluster_bootstrap_percentile",
                "samples": r6.BOOTSTRAP_SAMPLES,
                "seed": r6.BOOTSTRAP_SEED,
            },
        },
        "limitations": [
            "Fresh independent confirmation contains only 2-hop questions.",
            "Legacy E4.6 trials have no saved fused-shortlist coverage; those metrics remain null.",
            (
                "Formal source rows and manifest are preserved; no raw prompts, completions, "
                "or provider ledger are exported here."
            ),
        ],
    }

    exported = {
        "scope.json": scope,
        "manifest.json": sanitize_manifest(manifest),
        "pool_provenance.json": pool,
        "summary.json": corrected,
        "historical_diagnosis_trials.json": {"rows": trial_rows["historical_diagnosis"]},
        "fresh_confirmation_trials.json": {"rows": trial_rows["fresh_confirmation"]},
    }
    evidence_directory.mkdir(parents=True, exist_ok=True)
    for filename, payload in exported.items():
        _write_json(evidence_directory / filename, payload)
    relative_paths = [f"docs/reviews/evidence/exp-e47/{filename}" for filename in exported]
    section = _report_section(
        original=original,
        recomputed=recomputed,
        scope=scope,
        evidence_paths=relative_paths,
    )
    old_report = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
    if REPORT_MARKER in old_report:
        old_report = old_report[: old_report.index(REPORT_MARKER)].rstrip() + "\n\n"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(old_report + section, encoding="utf-8")
    return {
        "status": "EXPORTED_OFFLINE_NO_PROVIDER_CALLS",
        "run_id": original["run_id"],
        "output_files": [str(evidence_directory / filename) for filename in exported],
        "report": str(report_path),
        "run_summary_unchanged": True,
        "billing_export_performed": False,
        "historical_prior_baseline_rows": len(baseline_rows),
        "historical_new_trial_rows": len(trial_rows["historical_diagnosis"]),
        "fresh_trial_rows": len(trial_rows["fresh_confirmation"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--pool-provenance", type=Path, default=DEFAULT_POOL)
    parser.add_argument("--job-status", type=Path, default=DEFAULT_JOB_STATUS)
    parser.add_argument("--evidence-dir", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--report", type=Path, default=REPORT)
    args = parser.parse_args()
    print(
        json.dumps(
            export_r6_evidence(
                args.run_dir,
                pool_path=args.pool_provenance,
                job_status_path=args.job_status,
                evidence_directory=args.evidence_dir,
                report_path=args.report,
            ),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
