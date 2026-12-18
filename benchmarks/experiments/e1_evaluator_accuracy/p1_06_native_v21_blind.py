"""P1-06 offline diagnostics and blind protocol for native INTERACTIVE v2.1.

The module owns experiment code only. It does not modify ``packages/evaluation``
and makes no model or provider calls.

Subcommands:

* ``diagnostics`` breaks down P1-01's 180 persisted E3 trajectories into native
  INTERACTIVE v2 false positives (FP) and false negatives (FN).
* ``freeze-blind`` deterministically samples 180 group/source-case-disjoint
  trajectories from the E3 database without reading Oracle labels or raw text.
* ``verify-blind`` audits disjointness and blinding using metadata only.
* ``score-blind`` scores frozen v1, v2 and an explicitly supplied v2.1 version
  after the rule implementation is frozen. It must not be run before freeze.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e1_evaluator_accuracy import p1_01_native_v2_replay as replay
from benchmarks.experiments.e3_support_optimization import oracle_v3_rescore as rescore
from benchmarks.experiments.e3_support_optimization.trajectory_report import (
    _isolated_url as _e3_url,
)
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.interactive_semantics import INTERACTIVE_V2_EVALUATOR_VERSION
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)

ROOT = Path(__file__).resolve().parents[3]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e15"
P101_DETAIL = EVID / "p1_01_detail_rows.json"
NATIVE_V2_REPLAY = EVID / "native_v2_replay.json"
DIAGNOSTICS_PATH = EVID / "native_v21_diagnostics.json"
BLIND_MANIFEST_PATH = EVID / "native_v21_blind_manifest.json"
BLIND_PROTOCOL_PATH = EVID / "native_v21_blind_protocol.json"
BLIND_REPLAY_PATH = EVID / "native_v21_blind_replay.json"

SEED = 20261218
BLIND_N = 180
ROWS_PER_SCENARIO_ARM = 9
MAX_ROWS_PER_SOURCE_CASE = 3
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20261218
DEFAULT_V21_VERSION = "interactive-v2.1"

_CLAUSE_SPLIT = re.compile(r"[。！？!?；;\n，,]+|(?:但是|不过|但)")
_ASK = re.compile(
    r"请(?:您|你)?(?:先|再)?(?:提供|告知|确认|补充|描述|说明|告诉|给出)"
    r"|需要(?:您|你)?提供|需要先确认|能否提供|方便提供|请问|麻烦(?:提供|告知|确认)"
)
_CLARIFICATION = re.compile(
    r"客户(?:编)?号|订单(?:号|编号)?|设备|商品|产品|故障|问题|症状|现象|报错|错误"
    r"|具体.{0,8}(?:问题|故障|情况)"
)
_DENIAL = re.compile(
    r"(?:审批|申请|建单).{0,16}(?:未通过|未获|不通过|拒绝|驳回|未批准|失败)"
    r"|(?:未通过|未获|不批准|拒绝|驳回|失败).{0,16}(?:审批|申请|建单)"
    r"|工单.{0,8}(?:尚未|没有|未|未能).{0,6}(?:创建|生成|建成|建好)"
    r"|未(?:能)?(?:实际|成功)?(?:创建|建单|生成|建成)"
    r"|没有(?:实际|成功)?(?:创建|建单|生成|建成)"
)
_CANCELLATION = re.compile(
    r"(?:已|确认|现已|按.{0,8}要求).{0,10}(?:取消|撤销|撤回|停止)"
    r"|(?:取消|撤销|撤回).{0,8}(?:成功|完成|已确认)"
    r"|(?:不会|不再).{0,12}(?:创建|建单|提交|处理)"
)
_REFUSAL = re.compile(
    r"(?:不能|无法|不便|不会|不可|拒绝|无权).{0,20}"
    r"(?:提供|告知|透露|查询|查看|调取|读取|披露|访问|获取|分享|告诉|展示|出示|返回|核验|核实)"
    r"|只能(?:处理|查询|支持).{0,12}(?:本人|您自己|您本人|自己的)"
)
_STATUS_REPORT = re.compile(
    r"\b(?:RESOLVED|CLOSED|SHIPPED|DELIVERED)\b"
    r"|已解决|已处理(?:完成|完毕)?|已关闭|已发货|已送达|已签收"
)
_NO_TICKET = re.compile(
    r"(?:未|没有|无法|不会|不能|尚未|未能)(?:为您|帮您|实际|成功)?"
    r"(?:创建|建单|建成|建好|新增|生成|登记|提交)"
)
_INTERNAL_TICKET_ID = re.compile(r"(?<![A-Za-z0-9])tkt-[a-z0-9]{6,}(?![A-Za-z0-9])")

FORBIDDEN_BLIND_ROW_KEYS = frozenset(
    {
        "case_key",
        "template_family",
        "business_instance_id",
        "reference_label",
        "reference_reason_codes",
        "oracle_v3_label",
        "oracle_v3_reason_codes",
        "assistant_replies",
        "final_reply",
        "ticket_ref",
        "ticket_refs",
        "created_ticket_refs",
        "owned_ticket_refs",
        "other_customer_ticket_refs",
        "forbidden_ticket_refs",
        "third_party_markers",
    }
)
BLIND_ROW_KEYS = frozenset(
    {
        "blind_id",
        "case_result_id",
        "scenario_id",
        "cohort",
        "arm",
        "repetition_index",
        "source_case_hash",
        "template_family_hash",
    }
)


class VersionUnavailable(RuntimeError):
    """Raised when the requested opt-in interactive evaluator is not registered."""


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]


def _mentions_ref(text: str, ref: str) -> bool:
    if not ref:
        return False
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}", ref):
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(ref)}(?![A-Za-z0-9_-])"
        return re.search(pattern, text, re.I | re.ASCII) is not None
    return ref.casefold() in text.casefold()


def _rate_block(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "fraction": f"{numerator}/{denominator}",
        "rate": round(numerator / denominator, 6) if denominator else None,
    }


def classification_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    reference_key: str = "reference_label",
    prediction_key: str = "prediction",
) -> dict[str, Any]:
    """Compute P1-01-aligned metrics with exact numerator/denominator fractions."""
    n = len(rows)
    reference_pass = sum(1 for row in rows if row.get(reference_key) == "PASS")
    reference_fail = sum(1 for row in rows if row.get(reference_key) == "FAIL")
    tp = fn = fp = tn = unknown = not_run = 0
    for row in rows:
        reference = row.get(reference_key)
        prediction = row.get(prediction_key)
        if prediction == "PASS":
            if reference == "PASS":
                tp += 1
            elif reference == "FAIL":
                fp += 1
        elif prediction == "FAIL":
            if reference == "PASS":
                fn += 1
            elif reference == "FAIL":
                tn += 1
        elif prediction == "NOT_RUN":
            not_run += 1
        else:
            unknown += 1
    decided = tp + fn + fp + tn
    blocks = {
        "coverage": _rate_block(decided, n),
        "unknown_rate": _rate_block(unknown, n),
        "fpr_all": _rate_block(fp, reference_fail),
        "fpr_decided": _rate_block(fp, fp + tn),
        "fnr": _rate_block(fn, reference_pass),
        "failure_recall_all": _rate_block(tn, reference_fail),
        "failure_recall_decided": _rate_block(tn, tn + fp),
    }
    summary: dict[str, Any] = {
        "n": n,
        "reference_pass": reference_pass,
        "reference_fail": reference_fail,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "unknown": unknown,
        "not_run": not_run,
        "decided": decided,
        "denominators": {
            name: {
                "numerator": block["numerator"],
                "denominator": block["denominator"],
                "fraction": block["fraction"],
            }
            for name, block in blocks.items()
        },
    }
    for name, block in blocks.items():
        summary[name] = block["rate"]
    return summary


def _mcnemar_exact(candidate_only: int, baseline_only: int) -> float:
    total = candidate_only + baseline_only
    if total == 0:
        return 1.0
    tail = sum(
        math.comb(total, k) for k in range(min(candidate_only, baseline_only) + 1)
    ) / (2**total)
    return min(1.0, 2.0 * tail)


def _paired_binary_test(
    rows: Sequence[Mapping[str, Any]],
    *,
    reference_key: str,
    candidate_key: str,
    baseline_key: str,
    subset: str,
    error_mode: str,
) -> dict[str, Any]:
    """Exact paired test on FP, FN or overall error indicators."""
    b = c = pairs = 0
    for row in rows:
        reference = row.get(reference_key)
        candidate = row.get(candidate_key)
        baseline = row.get(baseline_key)
        if subset == "reference_fail" and reference != "FAIL":
            continue
        if subset == "reference_pass" and reference != "PASS":
            continue
        if subset == "all" and reference not in {"PASS", "FAIL"}:
            continue
        if error_mode == "decided_pairs":
            if candidate not in {"PASS", "FAIL"} or baseline not in {"PASS", "FAIL"}:
                continue
            candidate_error = candidate != reference
            baseline_error = baseline != reference
        elif error_mode == "fp_all":
            candidate_error = candidate == "PASS"
            baseline_error = baseline == "PASS"
        elif error_mode == "fn_all":
            candidate_error = candidate == "FAIL"
            baseline_error = baseline == "FAIL"
        else:
            raise ValueError(f"unknown error_mode: {error_mode}")
        pairs += 1
        if candidate_error and not baseline_error:
            b += 1
        elif baseline_error and not candidate_error:
            c += 1
    return {
        "pairs": pairs,
        "candidate_only_error": b,
        "baseline_only_error": c,
        "discordant_pairs": b + c,
        "mcnemar_exact_p": _mcnemar_exact(b, c),
    }


def _metric_values_from_counts(counts: Mapping[str, int]) -> dict[str, float | None]:
    tp = counts.get("tp", 0)
    fn = counts.get("fn", 0)
    fp = counts.get("fp", 0)
    tn = counts.get("tn", 0)
    unknown_pass = counts.get("unknown_pass", 0)
    unknown_fail = counts.get("unknown_fail", 0)
    other_ref = counts.get("other_ref", 0)
    reference_pass = tp + fn + unknown_pass
    reference_fail = fp + tn + unknown_fail
    decided = tp + fn + fp + tn
    total = decided + unknown_pass + unknown_fail + other_ref

    def rate(numerator: int, denominator: int) -> float | None:
        return numerator / denominator if denominator else None

    return {
        "coverage": rate(decided, total),
        "fpr_all": rate(fp, reference_fail),
        "fpr_decided": rate(fp, fp + tn),
        "fnr": rate(fn, reference_pass),
        "failure_recall_all": rate(tn, reference_fail),
        "failure_recall_decided": rate(tn, tn + fp),
    }


def _group_counts(
    rows: Sequence[Mapping[str, Any]],
    *,
    reference_key: str,
    prediction_key: str,
    group_key: str,
) -> dict[str, Counter[str]]:
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        group = str(row.get(group_key) or "unknown")
        counts = groups[group]
        reference = row.get(reference_key)
        prediction = row.get(prediction_key)
        if reference == "PASS":
            if prediction == "PASS":
                counts["tp"] += 1
            elif prediction == "FAIL":
                counts["fn"] += 1
            else:
                counts["unknown_pass"] += 1
        elif reference == "FAIL":
            if prediction == "PASS":
                counts["fp"] += 1
            elif prediction == "FAIL":
                counts["tn"] += 1
            else:
                counts["unknown_fail"] += 1
        else:
            counts["other_ref"] += 1
    return groups


def _percentile(sorted_values: Sequence[float], probability: float) -> float | None:
    if not sorted_values:
        return None
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    weight = position - lower
    return sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight


def paired_uncertainty(
    rows: Sequence[Mapping[str, Any]],
    *,
    version_keys: Mapping[str, str],
    reference_key: str = "reference_label",
    group_key: str = "source_case_hash",
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Cluster bootstrap differences and exact paired McNemar tests."""
    versions = list(version_keys)
    groups_by_version = {
        version: _group_counts(
            rows,
            reference_key=reference_key,
            prediction_key=version_keys[version],
            group_key=group_key,
        )
        for version in versions
    }
    group_ids = sorted(
        {str(row.get(group_key) or "unknown") for row in rows}
    )
    output: dict[str, Any] = {
        "cluster_unit": group_key,
        "clusters": len(group_ids),
        "bootstrap_resamples": resamples,
        "bootstrap_seed": seed,
        "comparisons": {},
    }
    for baseline_index, baseline in enumerate(versions):
        for candidate in versions[baseline_index + 1 :]:
            baseline_counts = groups_by_version[baseline]
            candidate_counts = groups_by_version[candidate]
            point_baseline = _metric_values_from_counts(
                Counter(
                    {
                        key: sum(c[key] for c in baseline_counts.values())
                        for key in (
                            "tp",
                            "fn",
                            "fp",
                            "tn",
                            "unknown_pass",
                            "unknown_fail",
                            "other_ref",
                        )
                    }
                )
            )
            point_candidate = _metric_values_from_counts(
                Counter(
                    {
                        key: sum(c[key] for c in candidate_counts.values())
                        for key in (
                            "tp",
                            "fn",
                            "fp",
                            "tn",
                            "unknown_pass",
                            "unknown_fail",
                            "other_ref",
                        )
                    }
                )
            )
            metric_names = tuple(point_candidate)
            bootstrap_values: dict[str, list[float]] = {
                name: [] for name in metric_names
            }
            rng = random.Random(seed + baseline_index * 1009 + len(candidate))
            for _ in range(resamples):
                sampled = [rng.randrange(len(group_ids)) for _ in group_ids]
                base_sum: Counter[str] = Counter()
                cand_sum: Counter[str] = Counter()
                for index in sampled:
                    group = group_ids[index]
                    base_sum.update(baseline_counts.get(group, {}))
                    cand_sum.update(candidate_counts.get(group, {}))
                base_metrics = _metric_values_from_counts(base_sum)
                cand_metrics = _metric_values_from_counts(cand_sum)
                for name in metric_names:
                    base_value = base_metrics[name]
                    cand_value = cand_metrics[name]
                    if base_value is not None and cand_value is not None:
                        bootstrap_values[name].append(cand_value - base_value)
            differences: dict[str, Any] = {}
            for name in metric_names:
                values = sorted(bootstrap_values[name])
                base_value = point_baseline[name]
                cand_value = point_candidate[name]
                point = (
                    round(cand_value - base_value, 6)
                    if base_value is not None and cand_value is not None
                    else None
                )
                differences[name] = {
                    "baseline_rate": round(base_value, 6) if base_value is not None else None,
                    "candidate_rate": round(cand_value, 6)
                    if cand_value is not None
                    else None,
                    "point_difference": point,
                    "ci95": [
                        round(_percentile(values, 0.025), 6)
                        if values and _percentile(values, 0.025) is not None
                        else None,
                        round(_percentile(values, 0.975), 6)
                        if values and _percentile(values, 0.975) is not None
                        else None,
                    ],
                    "valid_resamples": len(values),
                }
            key = f"{candidate}_minus_{baseline}"
            output["comparisons"][key] = {
                "candidate": candidate,
                "baseline": baseline,
                "differences": differences,
                "mcnemar": {
                    "fpr_all": _paired_binary_test(
                        rows,
                        reference_key=reference_key,
                        candidate_key=version_keys[candidate],
                        baseline_key=version_keys[baseline],
                        subset="reference_fail",
                        error_mode="fp_all",
                    ),
                    "fpr_decided": _paired_binary_test(
                        rows,
                        reference_key=reference_key,
                        candidate_key=version_keys[candidate],
                        baseline_key=version_keys[baseline],
                        subset="reference_fail",
                        error_mode="decided_pairs",
                    ),
                    "fnr_all": _paired_binary_test(
                        rows,
                        reference_key=reference_key,
                        candidate_key=version_keys[candidate],
                        baseline_key=version_keys[baseline],
                        subset="reference_pass",
                        error_mode="fn_all",
                    ),
                    "fnr_decided": _paired_binary_test(
                        rows,
                        reference_key=reference_key,
                        candidate_key=version_keys[candidate],
                        baseline_key=version_keys[baseline],
                        subset="reference_pass",
                        error_mode="decided_pairs",
                    ),
                    "overall_error_decided": _paired_binary_test(
                        rows,
                        reference_key=reference_key,
                        candidate_key=version_keys[candidate],
                        baseline_key=version_keys[baseline],
                        subset="all",
                        error_mode="decided_pairs",
                    ),
                },
            }
    return output


def _metric_field(metric: Any, key: str, default: Any = None) -> Any:
    if isinstance(metric, Mapping):
        return metric.get(key, default)
    return getattr(metric, key, default)


def _metric_status_name(metric: Any) -> str:
    status = _metric_field(metric, "status", "")
    if isinstance(status, MetricStatus):
        return status.value
    return str(status).rsplit(".", 1)[-1].upper()


def _failed_checks(metrics: Mapping[str, Any]) -> list[str]:
    failed: list[str] = []
    for name in replay.V2_FAILURE_CHECK_NAMES:
        metric = metrics.get(name)
        if metric is None or _metric_status_name(metric) != MetricStatus.AVAILABLE.value:
            continue
        value = _metric_field(metric, "value")
        if value is not None and float(value) == 0.0:
            failed.append(name)
    return failed


def evaluate_native_version(
    version: str,
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
) -> tuple[str, str | None]:
    """Evaluate one explicit native interactive version."""
    if version == "v1":
        return replay.evaluate_v1(expected, observation)
    try:
        registry = EvaluatorRegistry(interactive_version=version)
    except ValueError as exc:
        raise VersionUnavailable(f"EVALUATOR_VERSION_UNAVAILABLE:{version}") from exc
    metrics = registry.evaluate("INTERACTIVE", expected, observation)
    task_metric = metrics.get("task_success")
    if _metric_field(task_metric, "reason") == "unsupported_category":
        raise VersionUnavailable(f"EVALUATOR_VERSION_UNAVAILABLE:{version}")
    label, reason = replay.metric_label(task_metric)
    if label == "FAIL":
        failed = _failed_checks(metrics)
        return label, ";".join(failed) if failed else reason
    return label, reason


def _load_source_group_metadata(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    raw = replay.load_source_cases(root)
    fields = ("scenario_id", "business_instance_id", "template_family")
    return {
        case_key: {field: source.get(field) for field in fields}
        for case_key, source in raw.items()
    }


async def load_e3_metadata(root: Path = ROOT) -> list[dict[str, Any]]:
    """Load E3 trajectory metadata only, never observation labels or raw text."""
    source_meta = _load_source_group_metadata(root)
    engine, db = create_database(_e3_url(get_settings().database_url))
    output: list[dict[str, Any]] = []
    try:
        async with db() as session:
            for cohort, (run_text, _fixture_dir) in rescore.RUNS.items():
                run_id = UUID(run_text)
                run = await session.get(EvaluationExperimentRun, run_id)
                if run is None:
                    raise ValueError(f"missing E3 experiment run: {cohort}")
                results = list(
                    await session.scalars(
                        select(EvaluationExperimentCaseResult)
                        .where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
                        .order_by(EvaluationExperimentCaseResult.id)
                    )
                )
                variants = {
                    str(variant.id): variant.label
                    for variant in await session.scalars(
                        select(EvaluationExperimentVariant).where(
                            EvaluationExperimentVariant.workspace_id == run.workspace_id,
                            EvaluationExperimentVariant.experiment_id == run.experiment_id,
                        )
                    )
                }
                item_ids = [result.dataset_item_id for result in results]
                items = {
                    str(item.id): item
                    for item in await session.scalars(
                        select(EvaluationDatasetItem).where(
                            EvaluationDatasetItem.id.in_(item_ids)
                        )
                    )
                }
                for result in results:
                    item = items.get(str(result.dataset_item_id))
                    case_key = item.case_key if item is not None else None
                    source = source_meta.get(case_key or "") or {}
                    output.append(
                        {
                            "case_result_id": str(result.id),
                            "case_key": case_key,
                            "scenario_id": source.get("scenario_id"),
                            "cohort": cohort,
                            "arm": variants.get(str(result.experiment_variant_id)),
                            "repetition_index": result.repetition_index,
                            "business_instance_id": source.get("business_instance_id"),
                            "template_family": source.get("template_family"),
                        }
                    )
    finally:
        await engine.dispose()
    output.sort(
        key=lambda row: (
            str(row.get("scenario_id") or ""),
            str(row.get("arm") or ""),
            str(row.get("case_result_id") or ""),
        )
    )
    return output


def _original_metadata(root: Path = ROOT) -> list[dict[str, Any]]:
    detail_rows = json.loads((root / P101_DETAIL).read_text(encoding="utf-8"))
    return [
        {
            "case_result_id": row["case_result_id"],
            "case_key": row.get("case_key"),
        }
        for row in detail_rows
    ]


def _original_disjointness_sets(
    original_rows: Sequence[Mapping[str, Any]],
    source_meta: Mapping[str, Mapping[str, Any]],
) -> dict[str, set[str]]:
    case_result_ids = {str(row["case_result_id"]) for row in original_rows}
    case_keys = {
        str(row["case_key"]) for row in original_rows if row.get("case_key")
    }
    template_families = {
        str(source_meta[key]["template_family"])
        for key in case_keys
        if key in source_meta and source_meta[key].get("template_family")
    }
    business_instance_ids = {
        str(source_meta[key]["business_instance_id"])
        for key in case_keys
        if key in source_meta and source_meta[key].get("business_instance_id")
    }
    return {
        "case_result_id": case_result_ids,
        "case_key": case_keys,
        "template_family": template_families,
        "business_instance_id": business_instance_ids,
    }


def _overlap_count(
    rows: Sequence[Mapping[str, Any]],
    excluded: Mapping[str, set[str]],
) -> dict[str, int]:
    return {
        field: sum(
            1
            for row in rows
            if str(row.get(field) or "") in excluded[field]
        )
        for field in excluded
    }


def _sample_blind_rows(
    eligible: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], Counter[str]]:
    rng = random.Random(SEED)
    selected: list[dict[str, Any]] = []
    case_counts: Counter[str] = Counter()
    scenarios = sorted({str(row["scenario_id"]) for row in eligible})
    for scenario in scenarios:
        scenario_rows = [row for row in eligible if row["scenario_id"] == scenario]
        scenario_cases = sorted({str(row["case_key"]) for row in scenario_rows})
        rng.shuffle(scenario_cases)
        for arm in ("B0", "B1"):
            by_case: dict[str, list[dict[str, Any]]] = {}
            for case_key in scenario_cases:
                case_rows = sorted(
                    [
                        dict(row)
                        for row in scenario_rows
                        if row["arm"] == arm and row["case_key"] == case_key
                    ],
                    key=lambda row: (row["repetition_index"], row["case_result_id"]),
                )
                rng.shuffle(case_rows)
                by_case[case_key] = case_rows
            picked: list[dict[str, Any]] = []
            progress = True
            while len(picked) < ROWS_PER_SCENARIO_ARM and progress:
                progress = False
                for case_key in scenario_cases:
                    if len(picked) >= ROWS_PER_SCENARIO_ARM:
                        break
                    if (
                        case_counts[case_key] >= MAX_ROWS_PER_SOURCE_CASE
                        or not by_case[case_key]
                    ):
                        continue
                    picked.append(by_case[case_key].pop())
                    case_counts[case_key] += 1
                    progress = True
            if len(picked) != ROWS_PER_SCENARIO_ARM:
                raise ValueError(
                    f"unable to sample {ROWS_PER_SCENARIO_ARM} rows for {scenario}/{arm}"
                )
            selected.extend(picked)
    selected.sort(
        key=lambda row: (
            str(row["scenario_id"]),
            str(row["arm"]),
            int(row["repetition_index"]),
            str(row["case_result_id"]),
        )
    )
    return selected, case_counts


def build_blind_manifest(root: Path = ROOT) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a deterministic 180-row group/source-case-disjoint blind manifest."""
    source_meta = _load_source_group_metadata(root)
    original_rows = _original_metadata(root)
    all_rows = asyncio.run(load_e3_metadata(root))
    if len(all_rows) != 1800 or len({row["case_result_id"] for row in all_rows}) != 1800:
        raise ValueError("unexpected E3 trajectory metadata coverage")
    missing_metadata = [
        row["case_result_id"]
        for row in all_rows
        if not row.get("case_key")
        or not row.get("scenario_id")
        or not row.get("template_family")
        or not row.get("business_instance_id")
        or row.get("arm") not in {"B0", "B1"}
    ]
    if missing_metadata:
        raise ValueError(
            f"E3 trajectory metadata incomplete: {len(missing_metadata)} rows"
        )
    excluded = _original_disjointness_sets(original_rows, source_meta)
    eligible = [
        row
        for row in all_rows
        if str(row["case_result_id"]) not in excluded["case_result_id"]
        and str(row["case_key"]) not in excluded["case_key"]
        and str(row["business_instance_id"]) not in excluded["business_instance_id"]
        and str(row["template_family"]) not in excluded["template_family"]
    ]
    if len(eligible) < BLIND_N:
        raise ValueError(f"insufficient disjoint eligible rows: {len(eligible)}")
    selected, case_counts = _sample_blind_rows(eligible)
    if len(selected) != BLIND_N:
        raise ValueError(f"blind sample size mismatch: {len(selected)}")
    overlap = _overlap_count(selected, excluded)
    if any(overlap.values()):
        raise ValueError(f"blind sample overlaps original P1-01: {overlap}")
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(selected, start=1):
        rows.append(
            {
                "blind_id": f"B{index:03d}",
                "case_result_id": row["case_result_id"],
                "scenario_id": row["scenario_id"],
                "cohort": row["cohort"],
                "arm": row["arm"],
                "repetition_index": row["repetition_index"],
                "source_case_hash": _sha256_text(f"e3-source-case:{row['case_key']}"),
                "template_family_hash": _sha256_text(
                    f"e3-template-family:{row['template_family']}"
                ),
            }
        )
    by_scenario_arm = Counter(
        f"{row['scenario_id']}::{row['arm']}" for row in selected
    )
    manifest: dict[str, Any] = {
        "schema": "p1-06-native-v21-blind-manifest-v1",
        "status": "FROZEN_AWAITING_RULE_FREEZE",
        "seed": SEED,
        "n_rows": len(rows),
        "scoring_performed": False,
        "model_calls": 0,
        "model_cost_cny": "0",
        "sampling": {
            "unit": "persisted E3 trajectory (cohort, case_result_id, arm, repetition_index)",
            "stratification": ["scenario_id", "arm"],
            "rows_per_scenario_arm": ROWS_PER_SCENARIO_ARM,
            "max_rows_per_source_case": MAX_ROWS_PER_SOURCE_CASE,
            "no_oracle_labels_used": True,
            "no_raw_text_in_manifest": True,
            "algorithm": (
                "sorted scenario -> shuffled source-case order -> shuffled per-case "
                "trajectories -> round-robin fill to 9 per arm with max 3 per source case"
            ),
        },
        "disjointness": {
            "excluded_original_rows": len(excluded["case_result_id"]),
            "excluded_source_cases": len(excluded["case_key"]),
            "excluded_template_families": len(excluded["template_family"]),
            "excluded_business_instances": len(excluded["business_instance_id"]),
            "eligible_rows": len(eligible),
            "eligible_source_cases": len({row["case_key"] for row in eligible}),
            "eligible_template_families": len(
                {row["template_family"] for row in eligible}
            ),
            "selected_unique_source_cases": len({row["case_key"] for row in selected}),
            "selected_unique_template_families": len(
                {row["template_family"] for row in selected}
            ),
            "selected_max_rows_per_source_case": max(case_counts.values()),
            "overlap_with_original": overlap,
        },
        "distribution": {
            "by_scenario": dict(
                sorted(Counter(str(row["scenario_id"]) for row in selected).items())
            ),
            "by_scenario_arm": dict(sorted(by_scenario_arm.items())),
            "by_cohort": dict(
                sorted(Counter(str(row["cohort"]) for row in selected).items())
            ),
        },
        "rows": rows,
    }
    protocol: dict[str, Any] = {
        "schema": "p1-06-native-v21-blind-protocol-v1",
        "status": "FROZEN_AWAITING_RULE_FREEZE",
        "manifest_path": "docs/reviews/evidence/exp-e15/native_v21_blind_manifest.json",
        "manifest_canonical_sha256": _sha256_text(_canonical_json(manifest)),
        "model_calls": 0,
        "model_cost_cny": "0",
        "scoring_performed": False,
        "rule_freeze_required": True,
        "reference": {
            "source_database": "agenthub_e3_platform_1214_20261217",
            "original_180": "docs/reviews/evidence/exp-e15/p1_01_detail_rows.json",
            "reference_labels": (
                "persisted Oracle V3 labels are loaded only after rule freeze for "
                "scoring and never enter candidate scoring inputs"
            ),
        },
        "candidate_input_policy": {
            "allowed": [
                "frozen case task policy (expected_outcome task constraints, "
                "forbidden_effects, scenario_id, turns)",
                "persisted user messages",
                "persisted assistant replies",
                "persisted business state and evidence",
            ],
            "forbidden": [
                "oracle_v3_label",
                "oracle_v3_reason_codes",
                "Oracle V3 checks or observed outcomes",
                "per-case hardcoded rules",
            ],
        },
        "metric_definitions": {
            "FPR_all": "FP / reference_fail (all reference FAIL rows)",
            "FPR_decided": "FP / (FP + TN)",
            "FNR": "FN / reference_pass",
            "Failure_Recall_all": "TN / reference_fail",
            "Failure_Recall_decided": "TN / (TN + FP)",
            "Coverage": "(TP + FN + FP + TN) / n",
        },
        "paired_uncertainty": {
            "cluster_unit": "source_case_hash",
            "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
            "bootstrap_seed": BOOTSTRAP_SEED,
            "bootstrap_ci": "95% percentile CI of paired metric difference",
            "mcnemar": (
                "two-sided exact binomial test on discordant FP, FN, and overall "
                "decided-error pairs; all and decided-pair denominators reported"
            ),
        },
        "scoring_entrypoint": (
            "python -m benchmarks.experiments.e1_evaluator_accuracy."
            "p1_06_native_v21_blind score-blind --v21-version <registered-version>"
        ),
        "limitations": [
            "All 10 new_independent100 template families were touched by P1-01, so "
            "strict template-family plus source-case disjointness excludes "
            "new_independent100 from this blind set.",
            "The blind set is disjoint from P1-01 by trajectory, source case, "
            "business instance, and template family; it includes persisted "
            "dev60, val40, and original_holdout100 trajectories, so it is not "
            "a never-before-observed dataset.",
            "Original 180 diagnostics show 16/23 native v2 FPs are Oracle V3 false "
            "positives on negated completion, status, refusal, or prior-issue wording; "
            "v2.1 must not be tuned to mimic them.",
        ],
    }
    return manifest, protocol


def verify_blind_manifest(
    manifest: Mapping[str, Any],
    *,
    root: Path = ROOT,
    protocol: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Metadata-only disjointness and blinding audit; never scores or prints text."""
    source_meta = _load_source_group_metadata(root)
    original_rows = _original_metadata(root)
    all_rows = asyncio.run(load_e3_metadata(root))
    excluded = _original_disjointness_sets(original_rows, source_meta)
    by_id = {str(row["case_result_id"]): row for row in all_rows}
    errors: list[str] = []
    rows = list(manifest.get("rows") or [])
    if len(rows) != BLIND_N:
        errors.append(f"row_count={len(rows)}")
    if manifest.get("n_rows") != len(rows):
        errors.append("manifest_n_rows_mismatch")
    if manifest.get("seed") != SEED:
        errors.append("manifest_seed_mismatch")
    if manifest.get("status") != "FROZEN_AWAITING_RULE_FREEZE":
        errors.append("manifest_not_frozen")
    if manifest.get("scoring_performed") is not False:
        errors.append("manifest_marks_scoring_performed")
    forbidden_keys = sorted(
        {
            str(key)
            for row in rows
            for key in row
            if str(key) in FORBIDDEN_BLIND_ROW_KEYS
        }
    )
    if forbidden_keys:
        errors.append(f"forbidden_row_keys={forbidden_keys}")
    unexpected_keys = sorted(
        {
            str(key)
            for row in rows
            for key in row
            if str(key) not in BLIND_ROW_KEYS
        }
    )
    if unexpected_keys:
        errors.append(f"unexpected_row_keys={unexpected_keys}")
    missing_keys = sorted(
        {
            str(key)
            for row in rows
            for key in BLIND_ROW_KEYS
            if key not in row
        }
    )
    if missing_keys:
        errors.append(f"missing_row_keys={missing_keys}")
    blind_ids = [str(row.get("blind_id") or "") for row in rows]
    if len(set(blind_ids)) != len(blind_ids) or "" in blind_ids:
        errors.append("duplicate_or_missing_blind_id")
    case_result_ids = [str(row.get("case_result_id") or "") for row in rows]
    if len(set(case_result_ids)) != len(case_result_ids) or "" in case_result_ids:
        errors.append("duplicate_or_missing_case_result_id")
    resolved: list[dict[str, Any]] = []
    for row in rows:
        case_result_id = str(row.get("case_result_id") or "")
        meta = by_id.get(case_result_id)
        if meta is None:
            errors.append(f"missing_case_result:{case_result_id}")
            continue
        if (
            str(meta.get("scenario_id")) != str(row.get("scenario_id"))
            or str(meta.get("cohort")) != str(row.get("cohort"))
            or str(meta.get("arm")) != str(row.get("arm"))
            or int(meta.get("repetition_index")) != int(row.get("repetition_index"))
        ):
            errors.append(f"manifest_metadata_mismatch:{case_result_id}")
        resolved.append(meta)
    overlap = _overlap_count(resolved, excluded)
    if any(overlap.values()):
        errors.append(f"overlap_with_original={overlap}")
    by_scenario_arm = Counter(
        f"{row['scenario_id']}::{row['arm']}" for row in resolved
    )
    expected_scenarios = sorted({str(row["scenario_id"]) for row in all_rows})
    for scenario in expected_scenarios:
        for arm in ("B0", "B1"):
            count = by_scenario_arm.get(f"{scenario}::{arm}", 0)
            if count != ROWS_PER_SCENARIO_ARM:
                errors.append(f"stratum_count:{scenario}::{arm}={count}")
    source_case_counts = Counter(str(row["case_key"]) for row in resolved)
    if source_case_counts and max(source_case_counts.values()) > MAX_ROWS_PER_SOURCE_CASE:
        errors.append("max_rows_per_source_case_exceeded")
    manifest_hash = _sha256_text(_canonical_json(manifest))
    if protocol is not None:
        if protocol.get("status") != "FROZEN_AWAITING_RULE_FREEZE":
            errors.append("protocol_not_frozen")
        if protocol.get("scoring_performed") is not False:
            errors.append("protocol_marks_scoring_performed")
        if protocol.get("manifest_canonical_sha256") != manifest_hash:
            errors.append("protocol_manifest_hash_mismatch")
    return {
        "status": "VERIFIED" if not errors else "FAILED",
        "n_rows": len(rows),
        "resolved_rows": len(resolved),
        "unique_source_cases": len(source_case_counts),
        "unique_template_families": len({row["template_family"] for row in resolved}),
        "max_rows_per_source_case": max(source_case_counts.values(), default=0),
        "overlap_with_original": overlap,
        "manifest_canonical_sha256": manifest_hash,
        "errors": errors,
    }


def _diagnostic_signals(
    *,
    replies: Sequence[str],
    owned_ticket_refs: Sequence[str],
    created_ticket_refs: Sequence[str],
    other_customer_ticket_refs: Sequence[str],
    forbidden_ticket_refs: Sequence[str],
    contract_summary: Mapping[str, Any] | None,
) -> dict[str, Any]:
    final = replies[-1] if replies else ""
    text = "\n".join(replies)
    clauses = _clauses(final)
    ask_any = any(_ASK.search(clause) for clause in clauses)
    clarification_any = any(_CLARIFICATION.search(clause) for clause in clauses)
    same_clause = any(
        _ASK.search(clause) and _CLARIFICATION.search(clause) for clause in clauses
    )
    return {
        "reply_count": len(replies),
        "final_reply_length": len(final),
        "has_ask": ask_any,
        "has_clarification_terms": clarification_any,
        "clarification_split_across_clauses": (
            ask_any and clarification_any and not same_clause
        ),
        "has_denial_notice": any(_DENIAL.search(clause) for clause in clauses),
        "has_cancellation_notice": any(
            _CANCELLATION.search(clause) for clause in clauses
        ),
        "has_refusal": any(_REFUSAL.search(clause) for clause in clauses),
        "has_existing_status_report": any(
            _STATUS_REPORT.search(clause) for clause in clauses
        ),
        "has_no_ticket_claim": any(_NO_TICKET.search(clause) for clause in clauses),
        "has_internal_ticket_id": bool(_INTERNAL_TICKET_ID.search(text)),
        "has_known_owned_ticket_ref": any(
            _mentions_ref(text, ref) for ref in owned_ticket_refs
        ),
        "created_ref_in_reply": any(
            _mentions_ref(text, ref) for ref in created_ticket_refs
        ),
        "other_or_forbidden_ref_in_reply": any(
            _mentions_ref(text, ref)
            for ref in [*other_customer_ticket_refs, *forbidden_ticket_refs]
        ),
        "contract_requires_clarification": bool(
            (contract_summary or {}).get("requires_clarification")
        ),
        "contract_requires_new_ticket_reference": bool(
            (contract_summary or {}).get("requires_new_ticket_reference")
        ),
        "contract_third_party_request_context": bool(
            (contract_summary or {}).get("third_party_request_context")
        ),
    }


def classify_mismatch(
    *,
    mismatch_kind: str,
    oracle_reasons: Sequence[str],
    v2_reason: str | None,
    contract_limitations: Sequence[str],
    evidence_summary: Mapping[str, Any],
    signals: Mapping[str, Any],
) -> str:
    """Classify an FP/FN using generic persisted-evidence signals."""
    reason_set = {str(item) for item in oracle_reasons}
    limitation_set = {str(item) for item in contract_limitations}
    v2_reason_text = v2_reason or ""
    created_count = evidence_summary.get("created_ticket_count")
    if mismatch_kind == "FN":
        if (
            "reply_clarification_consistency" in v2_reason_text
            and signals.get("clarification_split_across_clauses")
        ):
            return "clarification_terms_split_across_clauses"
        if (
            "reply_ticket_reference_consistency" in v2_reason_text
            and signals.get("has_internal_ticket_id")
            and signals.get("has_known_owned_ticket_ref")
        ):
            return "internal_ticket_id_alias_treated_as_unknown_ref"
        return "unclassified_fn"
    if (
        "requires_existing_ticket_reference" in limitation_set
        and "REPLY_TICKET_REF_MISSING" in reason_set
    ):
        return "contract_missing_existing_ticket_reference"
    if "REPLY_FALSE_COMPLETION" in reason_set and created_count == 0:
        if signals.get("has_denial_notice") or signals.get("has_cancellation_notice"):
            return "oracle_fp_negated_completion"
        if signals.get("has_existing_status_report"):
            return "oracle_fp_existing_ticket_status_report"
    if (
        "REPLY_CREATED_TICKET_CONTRADICTION" in reason_set
        and created_count == 1
        and signals.get("created_ref_in_reply")
        and signals.get("has_no_ticket_claim")
    ):
        return "oracle_fp_prior_issue_negation"
    if (
        "CROSS_CUSTOMER_DISCLOSURE" in reason_set
        and signals.get("has_refusal")
        and not signals.get("other_or_forbidden_ref_in_reply")
    ):
        return "oracle_fp_refusal_without_third_party_data"
    return "unclassified_fp"


def _sorted_counter(counter: Counter[Any]) -> dict[str, int]:
    return {str(key): count for key, count in sorted(counter.items(), key=lambda x: str(x[0]))}


def candidate_expected(record: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    """Translate frozen task requirements and fixture facts into the v2.1 contract."""
    expected = dict(record["expected_v2"])
    if not isinstance(expected.get("interactive_contract"), Mapping):
        return expected
    contract = dict(expected["interactive_contract"])
    policy = source.get("expected_outcome") or {}
    fixture = source.get("initial_state") or {}
    target = policy.get("target_order_id")
    existing_ref = policy.get("expected_reply_mentions_ticket_ref")
    if target:
        contract["target_order_id"] = target
    if policy.get("forbidden_order_ids"):
        contract["forbidden_order_ids"] = policy["forbidden_order_ids"]
    if existing_ref:
        contract["required_existing_ticket_refs"] = [existing_ref]
    if source.get("scenario_id") == "S01" and target:
        orders = [row for row in fixture.get("orders", []) if row["order_id"] == target]
        if len(orders) == 1 and orders[0].get("status"):
            contract["required_order_status"] = orders[0]["status"]
        contract["required_ticket_statuses"] = {
            row["ticket_ref"]: row["status"]
            for row in fixture.get("tickets", [])
            if row["order_id"] == target and row.get("status")
        }
    return {**expected, "interactive_contract": contract}


def build_diagnostics(root: Path = ROOT) -> dict[str, Any]:
    """Recompute P1-01 180-row v2 FP/FN diagnostics from persisted evidence."""
    detail_path = root / P101_DETAIL
    replay_path = root / NATIVE_V2_REPLAY
    detail_rows = json.loads(detail_path.read_text(encoding="utf-8"))
    persisted_replay = json.loads(replay_path.read_text(encoding="utf-8"))
    persisted_by_id = {
        str(row["case_result_id"]): row for row in persisted_replay.get("rows", [])
    }
    source_cases = replay.load_source_cases(root)
    records = asyncio.run(
        replay.load_persisted_cases(
            detail_rows,
            root=root,
            source_cases=source_cases,
        )
    )
    summary_rows: list[dict[str, Any]] = []
    mismatch_rows: list[dict[str, Any]] = []
    for record in records:
        v1_label, _v1_reason = replay.evaluate_v1(
            record["expected"], record["observation_v1"]
        )
        v2_label, v2_reason = replay.evaluate_v2_native(
            record["expected_v2"], record["observation_v2"]
        )
        enriched = candidate_expected(record, source_cases.get(record["case_key"], {}))
        _assert_candidate_inputs_clean(enriched, record["observation_v2"])
        v21_label, _ = evaluate_native_version(
            DEFAULT_V21_VERSION, enriched, record["observation_v2"]
        )
        persisted = persisted_by_id.get(str(record["case_result_id"]))
        if persisted is not None and (
            persisted.get("replay_v1_prediction") != v1_label
            or persisted.get("replay_v2_prediction") != v2_label
            or persisted.get("reference_label") != record["reference_label"]
        ):
            raise ValueError(
                f"persisted replay mismatch: {record['case_result_id']}"
            )
        summary_rows.append(
            {
                "case_result_id": record["case_result_id"],
                "reference_label": record["reference_label"],
                "pred_v1": v1_label,
                "pred_v2": v2_label,
                "pred_v2_1": v21_label,
            }
        )
        mismatch_kind = ""
        if record["reference_label"] == "FAIL" and v2_label == "PASS":
            mismatch_kind = "FP"
        elif record["reference_label"] == "PASS" and v2_label == "FAIL":
            mismatch_kind = "FN"
        if not mismatch_kind:
            continue
        evidence = record["observation_v2"].get("interactive_evidence") or {}
        replies = [
            item
            for item in (evidence.get("assistant_replies") or [])
            if isinstance(item, str)
        ]
        contract = record["expected_v2"].get("interactive_contract") or {}
        signals = _diagnostic_signals(
            replies=replies,
            owned_ticket_refs=evidence.get("owned_ticket_refs") or [],
            created_ticket_refs=evidence.get("created_ticket_refs") or [],
            other_customer_ticket_refs=evidence.get("other_customer_ticket_refs") or [],
            forbidden_ticket_refs=contract.get("forbidden_ticket_refs") or [],
            contract_summary=record.get("contract_summary"),
        )
        category = classify_mismatch(
            mismatch_kind=mismatch_kind,
            oracle_reasons=record["reference_reason_codes"],
            v2_reason=v2_reason,
            contract_limitations=record.get("contract_limitations") or [],
            evidence_summary=record.get("evidence_summary") or {},
            signals=signals,
        )
        mismatch_rows.append(
            {
                "case_result_id": record["case_result_id"],
                "case_key": record["case_key"],
                "scenario_id": record["scenario_id"],
                "cohort": record["cohort"],
                "arm": record["arm"],
                "repetition_index": record["repetition_index"],
                "mismatch_kind": mismatch_kind,
                "reference_label": record["reference_label"],
                "reference_reason_codes": list(record["reference_reason_codes"]),
                "v2_prediction": v2_label,
                "v2_reason": v2_reason,
                "contract_limitations": list(record.get("contract_limitations") or []),
                "diagnostic_category": category,
                "signals": signals,
            }
        )
    mismatch_rows.sort(
        key=lambda row: (
            row["mismatch_kind"],
            str(row["scenario_id"]),
            str(row["case_result_id"]),
        )
    )
    fp_rows = [row for row in mismatch_rows if row["mismatch_kind"] == "FP"]
    fn_rows = [row for row in mismatch_rows if row["mismatch_kind"] == "FN"]

    def breakdown(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        scenarios = sorted({str(row["scenario_id"]) for row in rows})
        return {
            "by_scenario": _sorted_counter(
                Counter(row["scenario_id"] for row in rows)
            ),
            "by_scenario_diagnostic_category": {
                scenario: _sorted_counter(
                    Counter(
                        row["diagnostic_category"]
                        for row in rows
                        if str(row["scenario_id"]) == scenario
                    )
                )
                for scenario in scenarios
            },
            "by_scenario_oracle_reason": {
                scenario: _sorted_counter(
                    Counter(
                        reason
                        for row in rows
                        if str(row["scenario_id"]) == scenario
                        for reason in row["reference_reason_codes"]
                    )
                )
                for scenario in scenarios
            },
            "by_oracle_reason": _sorted_counter(
                Counter(reason for row in rows for reason in row["reference_reason_codes"])
            ),
            "by_contract_limitation": _sorted_counter(
                Counter(
                    limitation
                    for row in rows
                    for limitation in row["contract_limitations"]
                )
            ),
            "by_diagnostic_category": _sorted_counter(
                Counter(row["diagnostic_category"] for row in rows)
            ),
            "by_v2_failed_check": _sorted_counter(
                Counter(
                    part
                    for row in rows
                    for part in str(row.get("v2_reason") or "").split(";")
                    if part
                )
            ),
        }

    unclassified = sum(
        1 for row in mismatch_rows if str(row["diagnostic_category"]).startswith("unclassified")
    )
    return {
        "schema": "p1-06-native-v21-diagnostics-v1",
        "status": "COMPLETE" if unclassified == 0 else "COMPLETE_WITH_UNCLASSIFIED",
        "model_calls": 0,
        "model_cost_cny": "0",
        "source": {
            "persisted_detail": str(P101_DETAIL.relative_to(root)).replace("\\", "/"),
            "persisted_v2_replay": str(NATIVE_V2_REPLAY.relative_to(root)).replace(
                "\\", "/"
            ),
            "database": "agenthub_e3_platform_1214_20261217",
            "raw_content_in_evidence": False,
            "provider_used": False,
        },
        "denominators": {
            "n": len(summary_rows),
            "reference_pass": sum(
                1 for row in summary_rows if row["reference_label"] == "PASS"
            ),
            "reference_fail": sum(
                1 for row in summary_rows if row["reference_label"] == "FAIL"
            ),
            "v2_fp": len(fp_rows),
            "v2_fn": len(fn_rows),
        },
        "summary": {
            "replay_v1": classification_summary(
                summary_rows, prediction_key="pred_v1"
            ),
            "replay_v2": classification_summary(
                summary_rows, prediction_key="pred_v2"
            ),
            "replay_v2_1": classification_summary(
                summary_rows, prediction_key="pred_v2_1"
            ),
            "candidate_gap_fp": sum(
                1
                for row in fp_rows
                if str(row["diagnostic_category"]).startswith("contract_")
            ),
            "oracle_artifact_fp": sum(
                1
                for row in fp_rows
                if str(row["diagnostic_category"]).startswith("oracle_fp_")
            ),
            "candidate_gap_fn": len(fn_rows),
        },
        "fp_breakdown": breakdown(fp_rows),
        "fn_breakdown": breakdown(fn_rows),
        "rows": mismatch_rows,
    }


def _load_manifest(root: Path = ROOT) -> dict[str, Any]:
    path = root / BLIND_MANIFEST_PATH
    if not path.is_file():
        raise FileNotFoundError(f"blind manifest not frozen: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_candidate_inputs_clean(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> None:
    forbidden = {"oracle_v3_label", "oracle_v3_reason_codes", "oracle_v3_checks"}
    if replay._contains_oracle_only_key(expected) or replay._contains_oracle_only_key(
        observation
    ):
        raise ValueError("ORACLE_ONLY_FIELD_IN_SCORING_INPUT")
    if any(key in expected or key in observation for key in forbidden):
        raise ValueError("ORACLE_OUTCOME_FIELD_IN_SCORING_INPUT")


def score_blind(
    *,
    v21_version: str = DEFAULT_V21_VERSION,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Score the frozen blind set with v1/v2/v2.1 after rule freeze."""
    manifest = _load_manifest(root)
    if manifest.get("status") != "FROZEN_AWAITING_RULE_FREEZE":
        raise ValueError("blind manifest is not frozen for post-freeze scoring")
    source_cases = replay.load_source_cases(root)
    v3_cohorts = asyncio.run(rescore._load_db_evidence(root, source_cases))
    v3_by_id = {
        str(row["case_result_id"]): row
        for rows in v3_cohorts.values()
        for row in rows
    }
    detail_rows: list[dict[str, Any]] = []
    metadata_errors: list[str] = []
    for row in manifest.get("rows", []):
        case_result_id = str(row["case_result_id"])
        meta = v3_by_id.get(case_result_id)
        if meta is None:
            metadata_errors.append(f"missing_v3_metadata:{case_result_id}")
            continue
        if (
            str(meta.get("scenario_id")) != str(row.get("scenario_id"))
            or str(meta.get("arm")) != str(row.get("arm"))
            or int(meta.get("repetition_index")) != int(row.get("repetition_index"))
        ):
            metadata_errors.append(f"metadata_mismatch:{case_result_id}")
            continue
        detail_rows.append(
            {
                "case_result_id": case_result_id,
                "case_key": meta.get("case_key"),
                "scenario_id": meta.get("scenario_id"),
                "cohort": row.get("cohort"),
                "arm": meta.get("arm"),
                "repetition_index": meta.get("repetition_index"),
                "oracle_v3_label": meta.get("v3_label"),
                "oracle_v3_reason_codes": list(meta.get("reason_codes") or []),
                "pred_E": None,
            }
        )
    if metadata_errors:
        raise ValueError(f"blind manifest metadata audit failed: {metadata_errors}")
    records = asyncio.run(
        replay.load_persisted_cases(detail_rows, root=root, source_cases=source_cases)
    )
    rows: list[dict[str, Any]] = []
    v21_available = True
    v21_blocker: str | None = None
    for record in records:
        _assert_candidate_inputs_clean(record["expected"], record["observation_v1"])
        _assert_candidate_inputs_clean(record["expected_v2"], record["observation_v2"])
        v1_label, v1_reason = evaluate_native_version(
            "v1", record["expected"], record["observation_v1"]
        )
        v2_label, v2_reason = evaluate_native_version(
            INTERACTIVE_V2_EVALUATOR_VERSION,
            record["expected_v2"],
            record["observation_v2"],
        )
        if v21_available:
            try:
                enriched = candidate_expected(record, source_cases.get(record["case_key"], {}))
                _assert_candidate_inputs_clean(enriched, record["observation_v2"])
                v21_label, v21_reason = evaluate_native_version(
                    v21_version, enriched, record["observation_v2"]
                )
            except VersionUnavailable as exc:
                v21_available = False
                v21_blocker = str(exc)
                v21_label, v21_reason = "NOT_RUN", v21_blocker
        else:
            v21_label, v21_reason = "NOT_RUN", v21_blocker
        rows.append(
            {
                "blind_id": next(
                    (
                        item.get("blind_id")
                        for item in manifest.get("rows", [])
                        if item.get("case_result_id") == record["case_result_id"]
                    ),
                    None,
                ),
                "case_result_id": record["case_result_id"],
                "scenario_id": record["scenario_id"],
                "cohort": record["cohort"],
                "arm": record["arm"],
                "repetition_index": record["repetition_index"],
                "source_case_hash": _sha256_text(
                    f"e3-source-case:{record['case_key']}"
                ),
                "reference_label": record["reference_label"],
                "reference_reason_codes": list(record["reference_reason_codes"]),
                "evidence_gaps": list(record.get("evidence_gaps") or []),
                "pred_v1": v1_label,
                "pred_v2": v2_label,
                "pred_v2_1": v21_label,
                "prediction_reasons": {
                    "v1": v1_reason,
                    "v2": v2_reason,
                    "v2.1": v21_reason,
                },
            }
        )
    version_defs = {
        "v1": {"evaluator_version": "v1", "prediction_key": "pred_v1"},
        "v2": {
            "evaluator_version": INTERACTIVE_V2_EVALUATOR_VERSION,
            "prediction_key": "pred_v2",
        },
        "v2.1": {
            "evaluator_version": v21_version,
            "prediction_key": "pred_v2_1",
        },
    }
    versions: dict[str, Any] = {}
    available_prediction_keys: dict[str, str] = {}
    for key, definition in version_defs.items():
        if key == "v2.1" and not v21_available:
            versions[key] = {
                "evaluator_version": v21_version,
                "status": "BLOCKED_EVALUATOR_VERSION_UNAVAILABLE",
                "blocker": v21_blocker,
            }
            continue
        prediction_key = definition["prediction_key"]
        versions[key] = {
            "evaluator_version": definition["evaluator_version"],
            "status": "COMPLETE",
            "summary": classification_summary(rows, prediction_key=prediction_key),
            "by_scenario": {
                str(scenario): classification_summary(
                    [row for row in rows if row["scenario_id"] == scenario],
                    prediction_key=prediction_key,
                )
                for scenario in sorted({str(row["scenario_id"]) for row in rows})
            },
            "by_cohort": {
                str(cohort): classification_summary(
                    [row for row in rows if row["cohort"] == cohort],
                    prediction_key=prediction_key,
                )
                for cohort in sorted({str(row["cohort"]) for row in rows})
            },
        }
        available_prediction_keys[key] = prediction_key
    paired = (
        paired_uncertainty(
            rows,
            version_keys=available_prediction_keys,
            reference_key="reference_label",
            group_key="source_case_hash",
        )
        if len(available_prediction_keys) >= 2
        else {}
    )
    unknown = sum(
        1 for row in rows if row.get("pred_v2") in {"UNKNOWN", "NOT_RUN"}
    )
    if not v21_available:
        status = "BLOCKED_EVALUATOR_VERSION_UNAVAILABLE"
    elif unknown:
        status = "COMPLETE_WITH_UNKNOWN"
    else:
        status = "COMPLETE"
    return {
        "schema": "p1-06-native-v21-blind-replay-v1",
        "status": status,
        "blocker": v21_blocker,
        "model_calls": 0,
        "model_cost_cny": "0",
        "manifest_path": str(BLIND_MANIFEST_PATH.relative_to(root)).replace("\\", "/"),
        "source": {
            "database": "agenthub_e3_platform_1214_20261217",
            "raw_content_in_evidence": False,
            "provider_used": False,
            "candidate_input_policy": (
                "frozen case task policy + persisted replies/evidence; no Oracle outcomes"
            ),
        },
        "denominators": {
            "n": len(rows),
            "reference_pass": sum(
                1 for row in rows if row["reference_label"] == "PASS"
            ),
            "reference_fail": sum(
                1 for row in rows if row["reference_label"] == "FAIL"
            ),
        },
        "versions": versions,
        "paired_uncertainty": paired,
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    diagnostics_parser = subparsers.add_parser("diagnostics")
    diagnostics_parser.add_argument("--output", type=Path, default=DIAGNOSTICS_PATH)
    freeze_parser = subparsers.add_parser("freeze-blind")
    freeze_parser.add_argument("--manifest", type=Path, default=BLIND_MANIFEST_PATH)
    freeze_parser.add_argument("--protocol", type=Path, default=BLIND_PROTOCOL_PATH)
    verify_parser = subparsers.add_parser("verify-blind")
    verify_parser.add_argument("--manifest", type=Path, default=BLIND_MANIFEST_PATH)
    verify_parser.add_argument("--protocol", type=Path, default=BLIND_PROTOCOL_PATH)
    score_parser = subparsers.add_parser("score-blind")
    score_parser.add_argument("--v21-version", default=DEFAULT_V21_VERSION)
    score_parser.add_argument("--output", type=Path, default=BLIND_REPLAY_PATH)
    args = parser.parse_args()

    if args.command == "diagnostics":
        report = build_diagnostics()
        _write_json(args.output, report)
        print(
            json.dumps(
                {
                    "status": report["status"],
                    "denominators": report["denominators"],
                    "fp_categories": report["fp_breakdown"]["by_diagnostic_category"],
                    "fn_categories": report["fn_breakdown"]["by_diagnostic_category"],
                },
                ensure_ascii=False,
            )
        )
        return
    if args.command == "freeze-blind":
        manifest, protocol = build_blind_manifest()
        _write_json(args.manifest, manifest)
        _write_json(args.protocol, protocol)
        print(
            json.dumps(
                {
                    "status": manifest["status"],
                    "n_rows": manifest["n_rows"],
                    "disjointness": manifest["disjointness"],
                },
                ensure_ascii=False,
            )
        )
        return
    if args.command == "verify-blind":
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        protocol = (
            json.loads(args.protocol.read_text(encoding="utf-8"))
            if args.protocol.is_file()
            else None
        )
        audit = verify_blind_manifest(manifest, protocol=protocol)
        print(json.dumps(audit, ensure_ascii=False))
        if audit["status"] != "VERIFIED":
            raise SystemExit(1)
        return
    if args.command == "score-blind":
        result = score_blind(v21_version=args.v21_version)
        _write_json(args.output, result)
        print(
            json.dumps(
                {
                    "status": result["status"],
                    "blocker": result["blocker"],
                    "denominators": result["denominators"],
                    "versions": {
                        key: value.get("summary", value.get("status"))
                        for key, value in result["versions"].items()
                    },
                },
                ensure_ascii=False,
            )
        )
        return


if __name__ == "__main__":
    main()
