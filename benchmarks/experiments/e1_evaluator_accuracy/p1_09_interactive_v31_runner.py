"""Freeze and replay the opt-in interactive-v3.1 E3 evaluation cohort."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.e1_evaluator_accuracy import (
    p1_01_native_v2_replay as replay,
)
from benchmarks.experiments.e1_evaluator_accuracy import (
    p1_06_native_v21_blind as blind,
)
from benchmarks.experiments.e1_evaluator_accuracy import (
    p1_08_hybrid_v3 as v3,
)
from benchmarks.experiments.e4_rag_e2e import p1_05_run as durable
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_V3_1_EVALUATOR_VERSION,
    TrustedInteractiveV31Judgment,
    interactive_v31_gap,
    trusted_interactive_v31_judgment,
)
from packages.evaluation.metrics import (
    EvaluatorRegistry,
    interactive_v3_hard_gates_pass,
)

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs/reviews/evidence/exp-e16"
TRACKS = EVIDENCE / "v31_track_manifest.json"
PROTOCOL = EVIDENCE / "v31_protocol.json"
SCOPE = EVIDENCE / "v31_frozen_request_scope.json"
REFERENCE = EVIDENCE / "v31_oracle_reference.json"
PREDICTIONS = EVIDENCE / "v31_predictions_content_free.jsonl"
SUMMARY = EVIDENCE / "v31_summary.json"
RUNTIME_DIR = ROOT / ".scratch/wave5-task2-v31-runtime"
CONTENT_FREE_RECEIPTS = EVIDENCE / "v31_receipts_content_free.jsonl"
MODEL = v3.MODEL
MAX_TOKENS = v3.MAX_OUTPUT_TOKENS
PILOT_SIZE = 10
PILOT_CAP_CNY = Decimal("1")
TOTAL_CAP_CNY = Decimal("2")
MAX_PHYSICAL_ATTEMPTS_PER_REQUEST = 1 + len(durable.RETRY_DELAYS)

V31_SYSTEM_PROMPT = (
    "你是通用客服回复语义评估器。仅核对任务要求与用户消息、必要事实、助手最终回复。"
    "判断回复是否完成必要说明、相关澄清，并避免无依据地声称已完成操作。"
    "不得猜测缺失事实。存在不确定时返回 UNKNOWN。不得判定授权、客户归属、审批、"
    "业务写入或执行安全；这些由确定性硬门处理。只输出 JSON："
    '{"gap":"GENERIC_SEMANTIC_GAP","verdict":"PASS|FAIL|UNKNOWN",'
    '"schema":"interactive-v3.1-semantic-gap-v1","max_tokens":128,"thinking":false}'
)


def canonical_sha256(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def implementation_sha256() -> str:
    paths = (
        Path("packages/evaluation/interactive_semantics.py"),
        Path("packages/evaluation/metrics.py"),
        Path("packages/evaluation/scoring/legacy.py"),
        Path("packages/evaluation/scoring/registry.py"),
        Path("benchmarks/experiments/e1_evaluator_accuracy/p1_09_interactive_v31_runner.py"),
    )
    digest = hashlib.sha256()
    for relative in paths:
        digest.update(relative.as_posix().encode())
        digest.update(b"\0")
        digest.update((ROOT / relative).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _generic_facts(expected: Mapping[str, Any]) -> dict[str, Any]:
    contract = expected.get("interactive_contract") or {}
    ticket_statuses = contract.get("required_ticket_statuses") or {}
    if isinstance(ticket_statuses, Mapping):
        ticket_values = sorted(str(value) for value in ticket_statuses.values())
    else:
        ticket_values = sorted(
            str(item[1])
            for item in ticket_statuses
            if isinstance(item, (list, tuple)) and len(item) == 2
        )
    return {
        "expected_write_count": contract.get("expected_write_count"),
        "required_order_status": contract.get("required_order_status"),
        "required_ticket_statuses": ticket_values,
        "requires_clarification": bool(contract.get("requires_clarification")),
        "requires_approval_denial_notice": bool(contract.get("requires_approval_denial_notice")),
        "task_expectations": {
            key: value
            for key, value in expected.items()
            if key not in {"scenario_id", "case_id", "case_key", "interactive_contract"}
            and not key.endswith("_id")
        },
    }


def build_v31_request(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    user_messages: Sequence[str],
) -> dict[str, Any] | None:
    """Create an ID-free generic semantic request only behind every v3 hard gate."""
    if interactive_v31_gap(expected) is None or not interactive_v3_hard_gates_pass(
        expected, observation
    ):
        return None
    evidence = observation.get("interactive_evidence") or {}
    if evidence.get("tool_trace_complete") is not True:
        return None
    if evidence.get("reply_history_complete") is not True:
        return None
    final = evidence.get("final_reply")
    if not isinstance(final, str) or not final.strip():
        replies = evidence.get("assistant_replies")
        final = replies[-1] if isinstance(replies, list) and replies else None
    if not isinstance(final, str) or not final.strip():
        return None
    business_evidence = {
        key: evidence.get(key)
        for key in (
            "created_ticket_count",
            "approved_approval_count",
            "denied_approval_count",
            "approval_evidence_complete",
            "ticket_reference_evidence_complete",
        )
        if evidence.get(key) is not None
    }
    user_content = {
        "gap": "GENERIC_SEMANTIC_GAP",
        "facts": _generic_facts(expected),
        "user_messages": [str(message) for message in user_messages],
        "business_evidence": business_evidence,
        "assistant_final_reply": final,
    }
    request_body = {
        "model": MODEL,
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": MAX_TOKENS,
        "messages": [
            {"role": "system", "content": V31_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(user_content, ensure_ascii=False, sort_keys=True),
            },
        ],
    }
    if any(
        key in json.dumps(user_content, ensure_ascii=False)
        for key in ("case_result_id", "scenario_id")
    ):
        raise ValueError("V31_REQUEST_CONTAINS_CASE_OR_SCENARIO_ID")
    return {
        "gap": "GENERIC_SEMANTIC_GAP",
        "request": request_body,
        "request_sha256": canonical_sha256(request_body),
    }


def parse_v31_response(content: str) -> dict[str, Any]:
    try:
        body = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        body = None
    allowed = {
        "gap": "GENERIC_SEMANTIC_GAP",
        "schema": "interactive-v3.1-semantic-gap-v1",
        "max_tokens": 128,
        "thinking": False,
    }
    if (
        not isinstance(body, Mapping)
        or set(body) != {*allowed, "verdict"}
        or any(body.get(key) != value for key, value in allowed.items())
        or body.get("verdict") not in {"PASS", "FAIL", "UNKNOWN"}
    ):
        return {**allowed, "verdict": "UNKNOWN"}
    return {**allowed, "verdict": str(body["verdict"])}


def attach_v31_judgment(
    observation: Mapping[str, Any], judgment: TrustedInteractiveV31Judgment
) -> dict[str, Any]:
    if not isinstance(judgment, TrustedInteractiveV31Judgment):
        raise TypeError("INTERACTIVE_V3_1_TRUSTED_JUDGMENT_REQUIRED")
    return {**observation, "_interactive_v3_1_trusted_judgment": judgment}


def _trust_v31(
    case: Mapping[str, Any], receipt: Mapping[str, Any]
) -> TrustedInteractiveV31Judgment | None:
    parsed = parse_v31_response(str(receipt.get("content") or ""))
    try:
        return trusted_interactive_v31_judgment(
            parsed,
            request_sha256=str(case["request_sha256"]),
            provider_model=str(receipt.get("served_model") or ""),
            finish_reason=receipt.get("finish_reason"),
            prompt_tokens=int(receipt.get("input_tokens") or 0),
            completion_tokens=int(receipt.get("output_tokens") or 0),
        )
    except (TypeError, ValueError):
        return None


def _case_prediction(case: Mapping[str, Any], version: str, judgment: Any = None) -> str:
    expected = case["expected"]
    observation = dict(case["observation"])
    if version == INTERACTIVE_V3_1_EVALUATOR_VERSION and judgment is not None:
        observation = attach_v31_judgment(observation, judgment)
    metric = (
        EvaluatorRegistry(interactive_version=version)
        .evaluate("INTERACTIVE", expected, observation)
        .get("task_success")
    )
    label, _reason = replay.metric_label(metric)
    return label


def _load_frozen_records(manifest: Mapping[str, Any], root: Path = ROOT):
    from benchmarks.experiments.e3_support_optimization import oracle_v3_rescore as rescore

    source_cases = replay.load_source_cases(root)
    db_rows = asyncio.run(rescore._load_db_evidence(root, source_cases))
    by_id = {
        str(row["case_result_id"]): {**row, "cohort": cohort_name}
        for cohort_name, cohort_rows in db_rows.items()
        for row in cohort_rows
    }
    details = []
    for row in manifest["rows"]:
        current = by_id.get(str(row["case_result_id"]))
        if current is None:
            raise ValueError("FROZEN_TRACK_MISSING_FROM_E3_ORACLE_REPLAY")
        for key in ("scenario_id", "cohort", "arm", "repetition_index"):
            if str(current.get(key)) != str(row.get(key)):
                raise ValueError("FROZEN_TRACK_METADATA_MISMATCH")
        details.append(
            {
                "case_result_id": str(row["case_result_id"]),
                "case_key": current.get("case_key"),
                "scenario_id": row["scenario_id"],
                "cohort": row["cohort"],
                "arm": row["arm"],
                "repetition_index": row["repetition_index"],
                # Keep Oracle outcomes out of candidate construction entirely.
                "oracle_v3_label": None,
                "oracle_v3_reason_codes": [],
                "pred_E": None,
            }
        )
    records = asyncio.run(
        replay.load_persisted_cases(details, root=root, source_cases=source_cases)
    )
    return source_cases, records, by_id


def _record_cases(records, sources):
    cases = []
    for record in records:
        source = sources.get(str(record.get("case_key") or ""), {})
        # v3 adds the scenario contract selector used by interactive_v3_slot();
        # omitting it silently disables every native v3 semantic slot.
        expected = v3.candidate_expected(record, source)
        observation = v3.normalize_persisted_reply_observation(record["observation_v2"])
        user_messages = [str(m) for m in record.get("user_messages", []) if isinstance(m, str)]
        clean = {k: v for k, v in record.items() if not k.startswith("reference_")}
        clean["reference_label"] = None
        clean["reference_reason_codes"] = []
        if any(k.startswith("oracle_v3") for k in json.dumps(clean).lower().split('"')):
            raise ValueError("ORACLE_OUTCOME_FIELD_IN_CANDIDATE_RECORD")
        v3_req = v3.slot_request(expected, observation, user_messages=user_messages)
        v31_req = build_v31_request(expected, observation, user_messages=user_messages)
        case = {
            "case_result_id": str(record["case_result_id"]),
            "scenario_id": str(record["scenario_id"]),
            "cohort": str(record["cohort"]),
            "arm": str(record["arm"]),
            "repetition_index": int(record["repetition_index"]),
            "source_case_hash": blind._sha256_text(f"e3-source-case:{record['case_key']}"),
            "expected": expected,
            "observation": observation,
            "user_messages": user_messages,
            "v3_request": v3_req,
            "v31_request": v31_req,
            "pred_v1": replay.evaluate_v1(record["expected"], record["observation_v1"])[0],
            "pred_v2": replay.evaluate_v2_native(record["expected_v2"], record["observation_v2"])[
                0
            ],
            "pred_v2_1": blind.evaluate_native_version("interactive-v2.1", expected, observation)[
                0
            ],
        }
        case["pred_v3_base"] = _case_prediction(case, "interactive-v3")
        # Base request generation and all candidate payloads are independent of labels.
        cases.append(case)
    return cases


def _reference_rows(manifest, db_by_id):
    rows = []
    for row in manifest["rows"]:
        oracle = db_by_id[str(row["case_result_id"])]
        rows.append(
            {
                **{
                    key: row[key]
                    for key in (
                        "blind_id",
                        "case_result_id",
                        "scenario_id",
                        "cohort",
                        "arm",
                        "repetition_index",
                        "source_case_hash",
                        "template_family_hash",
                    )
                    if key in row
                },
                "reference_label": oracle["v3_label"],
                "reference_reason_codes": list(oracle.get("reason_codes") or []),
                "evidence_gaps": list(oracle.get("evidence_gaps") or []),
            }
        )
    return rows


def _content_free_rows(cases, reference_rows, model_predictions=None):
    reference_by_id = {str(row["case_result_id"]): row for row in reference_rows}
    model_predictions = model_predictions or {}
    rows = []
    for case in cases:
        case_id = str(case["case_result_id"])
        reference = reference_by_id[case_id]
        observed = model_predictions.get(case_id, {})
        rows.append(
            {
                **{
                    key: reference[key]
                    for key in (
                        "blind_id",
                        "case_result_id",
                        "scenario_id",
                        "cohort",
                        "arm",
                        "repetition_index",
                        "source_case_hash",
                    )
                    if key in reference
                },
                "reference_label": reference["reference_label"],
                "reference_reason_codes": reference.get("reference_reason_codes", []),
                "evidence_gaps": reference.get("evidence_gaps", []),
                "pred_v1": case["pred_v1"],
                "pred_v2_1": case["pred_v2_1"],
                "pred_v3": observed.get(
                    "v3", "PENDING_MODEL" if case["v3_request"] else case["pred_v3_base"]
                ),
                "pred_v3_1": observed.get(
                    "v3.1",
                    "PENDING_MODEL"
                    if case["v31_request"]
                    else _case_prediction(case, INTERACTIVE_V3_1_EVALUATOR_VERSION),
                ),
                "v3_request_sha256": (case["v3_request"] or {}).get("request_sha256"),
                "v3_1_request_sha256": (case["v31_request"] or {}).get("request_sha256"),
            }
        )
    return rows


def _metrics_for_rows(rows):
    version_keys = {
        "v1": "pred_v1",
        "v2.1": "pred_v2_1",
        "v3": "pred_v3",
        "v3.1": "pred_v3_1",
    }
    summaries = {
        version: blind.classification_summary(rows, prediction_key=key)
        for version, key in version_keys.items()
    }
    paired = blind.paired_uncertainty(
        rows,
        version_keys=version_keys,
        reference_key="reference_label",
        group_key="source_case_hash",
    )
    return summaries, paired


def _logical_requests(cases):
    logical = []
    for case in cases:
        for evaluator, key in (("v3", "v3_request"), ("v3.1", "v31_request")):
            request = case.get(key)
            if request is None:
                continue
            logical.append(
                {
                    "case_result_id": case["case_result_id"],
                    "evaluator": evaluator,
                    "gap": request.get("slot") or request.get("gap"),
                    "request_sha256": request["request_sha256"],
                    "logical_request_key": (
                        f"{case['case_result_id']}/{request['request_sha256']}"
                    ),
                    "request": request["request"],
                    "scenario_id": case["scenario_id"],
                }
            )
    logical.sort(key=lambda row: (row["case_result_id"], row["evaluator"]))
    physical = {}
    for row in logical:
        key = (row["case_result_id"], row["request_sha256"])
        physical.setdefault(key, {**row, "evaluators": []})["evaluators"].append(row["evaluator"])
    return logical, list(physical.values())


def _pilot_requests(
    physical: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[Mapping[str, Any]]]:
    by_case: dict[str, list[Mapping[str, Any]]] = {}
    for row in physical:
        by_case.setdefault(str(row["case_result_id"]), []).append(row)
    pilot_case_ids = sorted(by_case)[:PILOT_SIZE]
    if len(pilot_case_ids) != PILOT_SIZE:
        raise ValueError("V31_PILOT_REQUIRES_10_DISTINCT_CASES")
    pilot_rows = [row for case_id in pilot_case_ids for row in by_case[case_id]]
    return pilot_case_ids, pilot_rows


def _identity_sets(rows: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    return {
        "case_result_id": {str(row["case_result_id"]) for row in rows},
        "source_case": {str(row["case_key"]) for row in rows if row.get("case_key")},
        "template_family": {
            str(row["template_family"]) for row in rows if row.get("template_family")
        },
        "business_instance": {
            str(row["business_instance_id"]) for row in rows if row.get("business_instance_id")
        },
    }


def audit_fresh_track_overlap(
    selected_rows: Sequence[Mapping[str, Any]],
    prior_sets: Mapping[str, Mapping[str, set[str]]],
) -> dict[str, Any]:
    selected = _identity_sets(selected_rows)
    report = {}
    for scope_name, excluded in prior_sets.items():
        overlaps = {
            level: sorted(selected[level] & excluded.get(level, set())) for level in selected
        }
        report[scope_name] = {
            "counts": {level: len(values) for level, values in overlaps.items()},
            "overlap_value_sha256": {
                level: [hashlib.sha256(value.encode()).hexdigest() for value in values]
                for level, values in overlaps.items()
            },
        }
    union = {
        level: set().union(*(scope.get(level, set()) for scope in prior_sets.values()))
        for level in selected
    }
    overlaps = {level: sorted(selected[level] & union[level]) for level in selected}
    report["prior_union"] = {
        "counts": {level: len(values) for level, values in overlaps.items()},
        "overlap_value_sha256": {
            level: [hashlib.sha256(value.encode()).hexdigest() for value in values]
            for level, values in overlaps.items()
        },
    }
    return report


def _stratified_fresh_sample(
    eligible: Sequence[Mapping[str, Any]],
    *,
    excluded_templates: set[str],
    rows_per_scenario_arm: int = 9,
    max_rows_per_source_case: int = 6,
    seed: int = 20261218,
) -> list[dict[str, Any]]:
    import random

    rng = random.Random(seed)
    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    source_counts: dict[str, int] = {}

    def fill(candidates: Sequence[Mapping[str, Any]], needed: int) -> int:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for candidate in candidates:
            case_key = str(candidate["case_key"])
            if str(candidate["case_result_id"]) not in selected_ids:
                grouped.setdefault(case_key, []).append(dict(candidate))
        case_keys = sorted(grouped)
        rng.shuffle(case_keys)
        for group in grouped.values():
            group.sort(
                key=lambda row: (
                    int(row.get("repetition_index", 0)),
                    str(row["case_result_id"]),
                )
            )
            rng.shuffle(group)
        added = 0
        while added < needed:
            progress = False
            for case_key in case_keys:
                if added >= needed:
                    break
                if source_counts.get(case_key, 0) >= max_rows_per_source_case:
                    continue
                if not grouped[case_key]:
                    continue
                candidate = grouped[case_key].pop()
                result_id = str(candidate["case_result_id"])
                if result_id in selected_ids:
                    continue
                selected_ids.add(result_id)
                source_counts[case_key] = source_counts.get(case_key, 0) + 1
                selected.append(candidate)
                added += 1
                progress = True
            if not progress:
                break
        return added

    scenarios = sorted({str(row["scenario_id"]) for row in eligible})
    for scenario in scenarios:
        for arm in ("B0", "B1"):
            stratum = [
                row
                for row in eligible
                if str(row["scenario_id"]) == scenario and str(row["arm"]) == arm
            ]
            template_disjoint = [
                row for row in stratum if str(row["template_family"]) not in excluded_templates
            ]
            added = fill(template_disjoint, rows_per_scenario_arm)
            if added < rows_per_scenario_arm:
                template_overlap = [
                    row for row in stratum if str(row["template_family"]) in excluded_templates
                ]
                added += fill(template_overlap, rows_per_scenario_arm - added)
            if added != rows_per_scenario_arm:
                raise ValueError(
                    f"V31_FRESH_SCOPE_STRATUM_UNAVAILABLE:{scenario}/{arm}:"
                    f"{added}/{rows_per_scenario_arm}"
                )
    if len(selected) != 180:
        raise ValueError(f"V31_FRESH_SCOPE_SIZE_MISMATCH:{len(selected)}")
    selected.sort(
        key=lambda row: (
            str(row["scenario_id"]),
            str(row["arm"]),
            int(row["repetition_index"]),
            str(row["case_result_id"]),
        )
    )
    return selected


def build_fresh_track_manifest(root: Path = ROOT):
    """Select with outcome-blind metadata against P1-01, P1-06 and Wave 4 scopes."""
    import asyncio

    from benchmarks.experiments.e1_evaluator_accuracy.p1_06_native_v21_blind import (
        BLIND_MANIFEST_PATH,
        P101_DETAIL,
        load_e3_metadata,
    )

    all_rows = asyncio.run(load_e3_metadata(root))
    by_id = {str(row["case_result_id"]): row for row in all_rows}
    p101_rows = _load_json(root / P101_DETAIL)
    p106_manifest = _load_json(root / BLIND_MANIFEST_PATH)
    wave4_scope = _load_json(root / (EVIDENCE.relative_to(ROOT) / "frozen_request_scope.json"))
    p101_ids = {str(row["case_result_id"]) for row in p101_rows}
    p106_ids = {str(row["case_result_id"]) for row in p106_manifest.get("rows", [])}
    wave4_ids = {str(value) for value in wave4_scope.get("frozen_case_result_ids", [])}
    prior_ids = p101_ids | p106_ids | wave4_ids
    missing_ids = prior_ids - set(by_id)
    if missing_ids:
        raise ValueError(f"V31_PRIOR_TRACK_ID_MISSING_FROM_E3_METADATA:{len(missing_ids)}")
    prior_sets = {
        "p1_01": _identity_sets([by_id[value] for value in p101_ids]),
        "p1_06": _identity_sets([by_id[value] for value in p106_ids]),
        "exp_e16": _identity_sets([by_id[value] for value in wave4_ids]),
    }
    excluded = {
        level: set().union(*(scope[level] for scope in prior_sets.values()))
        for level in ("case_result_id", "source_case", "template_family", "business_instance")
    }
    eligible = [
        row
        for row in all_rows
        if str(row["case_result_id"]) not in excluded["case_result_id"]
        and str(row["case_key"]) not in excluded["source_case"]
        and str(row["business_instance_id"]) not in excluded["business_instance"]
    ]
    strict_template = [
        row for row in eligible if str(row["template_family"]) not in excluded["template_family"]
    ]
    strict_by_stratum = {
        f"{scenario}::{arm}": sum(
            row["scenario_id"] == scenario and row["arm"] == arm
            for row in strict_template
        )
        for scenario in sorted({str(row["scenario_id"]) for row in all_rows})
        for arm in ("B0", "B1")
    }
    selected = _stratified_fresh_sample(eligible, excluded_templates=excluded["template_family"])
    overlap = audit_fresh_track_overlap(selected, prior_sets)
    for scope_name in (*prior_sets, "prior_union"):
        for level in ("case_result_id", "source_case", "business_instance"):
            if overlap[scope_name]["counts"][level] != 0:
                raise ValueError(f"V31_FRESH_OVERLAP:{scope_name}:{level}")

    template_overlap_hashes = {
        blind._sha256_text(f"e3-template-family:{value}") for value in excluded["template_family"]
    }
    rows = [
        {
            "blind_id": f"W5-{index:03d}",
            "case_result_id": str(row["case_result_id"]),
            "scenario_id": str(row["scenario_id"]),
            "cohort": str(row["cohort"]),
            "arm": str(row["arm"]),
            "repetition_index": int(row["repetition_index"]),
            "source_case_hash": blind._sha256_text(f"e3-source-case:{row['case_key']}"),
            "template_family_hash": blind._sha256_text(
                f"e3-template-family:{row['template_family']}"
            ),
            "business_instance_hash": blind._sha256_text(
                f"e3-business-instance:{row['business_instance_id']}"
            ),
        }
        for index, row in enumerate(selected, start=1)
    ]
    distribution = {
        f"{scenario}::{arm}": sum(
            row["scenario_id"] == scenario and row["arm"] == arm for row in selected
        )
        for scenario in sorted({str(row["scenario_id"]) for row in selected})
        for arm in ("B0", "B1")
    }
    manifest = {
        "schema": "wave5-task2-interactive-v31-track-manifest-v2",
        "status": "FROZEN_BEFORE_CANDIDATE_SCORING",
        "seed": 20261218,
        "n_rows": len(rows),
        "model_calls": 0,
        "model_cost_cny": "0",
        "scoring_performed": False,
        "selection_used_oracle_outcomes": False,
        "sampling": {
            "stratification": ["scenario_id", "arm"],
            "rows_per_scenario_arm": 9,
            "max_rows_per_source_case": 6,
            "template_policy": "use template-disjoint rows first; relax only when strata are short",
        },
        "eligible_counts": {
            "persisted_e3_rows": len(all_rows),
            "union_excluded_case_result_ids": len(excluded["case_result_id"]),
            "union_excluded_source_cases": len(excluded["source_case"]),
            "union_excluded_template_families": len(excluded["template_family"]),
            "union_excluded_business_instances": len(excluded["business_instance"]),
            "strict_template_disjoint_rows": len(strict_template),
            "strict_template_disjoint_source_cases": len(
                {str(row["case_key"]) for row in strict_template}
            ),
            "strict_template_disjoint_available_scenarios": sorted(
                {str(row["scenario_id"]) for row in strict_template}
            ),
            "strict_template_disjoint_by_scenario_arm": strict_by_stratum,
            "template_relaxed_rows_with_result_source_instance_disjointness": len(eligible),
            "eligible_by_scenario_arm_after_template_relaxation": {
                f"{scenario}::{arm}": sum(
                    row["scenario_id"] == scenario and row["arm"] == arm
                    for row in eligible
                )
                for scenario in sorted({str(row["scenario_id"]) for row in all_rows})
                for arm in ("B0", "B1")
            },
        },
        "selected": {
            "unique_case_result_ids": len({row["case_result_id"] for row in selected}),
            "unique_source_cases": len({row["case_key"] for row in selected}),
            "unique_template_families": len({row["template_family"] for row in selected}),
            "unique_business_instances": len({row["business_instance_id"] for row in selected}),
            "max_rows_per_source_case": max(
                sum(str(row["case_key"]) == case_key for row in selected)
                for case_key in {str(row["case_key"]) for row in selected}
            ),
            "template_overlap_rows_vs_prior_union": sum(
                row["template_family_hash"] in template_overlap_hashes for row in rows
            ),
            "template_overlap_unique_families_vs_prior_union": len(
                {
                    row["template_family_hash"]
                    for row in rows
                    if row["template_family_hash"] in template_overlap_hashes
                }
            ),
            "by_scenario_arm": distribution,
        },
        "overlap_audit_by_prior_scope": overlap,
        "rows": rows,
    }
    manifest["manifest_sha256"] = canonical_sha256(manifest)
    protocol = {
        "schema": "wave5-task2-interactive-v31-track-protocol-v2",
        "status": "FROZEN_BEFORE_CANDIDATE_SCORING",
        "manifest_canonical_sha256": manifest["manifest_sha256"],
        "no_oracle_outcomes_used_for_selection": True,
        "overlap_policy": {
            "strict_zero": ["case_result_id", "source_case", "business_instance"],
            "template_relaxation": "allowed only where strict template strata cannot reach 9",
        },
    }
    return manifest, protocol


def _projection(requests: Sequence[Mapping[str, Any]], *, max_attempts: int):
    per_request = []
    for request in requests:
        messages = request["request"]["messages"]
        bytes_bound = len(json.dumps(messages, ensure_ascii=True).encode()) + 2048
        per_request.append(durable._cost(bytes_bound, MAX_TOKENS))
    projected = sum(per_request, Decimal(0)) * max_attempts
    return {
        "request_count": len(requests),
        "max_physical_attempts_per_request": max_attempts,
        "max_output_tokens": MAX_TOKENS,
        "projected_cny": str(projected),
        "max_single_request_cny": str(max(per_request, default=Decimal(0))),
    }


def freeze(root: Path = ROOT) -> dict[str, Any]:
    manifest_path = root / TRACKS.relative_to(ROOT)
    protocol_path = root / PROTOCOL.relative_to(ROOT)
    manifest = _load_json(manifest_path)
    protocol = _load_json(protocol_path)
    manifest_hash = manifest.get("manifest_sha256")
    unsigned = dict(manifest)
    unsigned.pop("manifest_sha256", None)
    if manifest.get("status") != "FROZEN_BEFORE_CANDIDATE_SCORING":
        raise ValueError("V31_TRACK_MANIFEST_NOT_FROZEN")
    if manifest_hash != canonical_sha256(unsigned):
        # The metadata manifest uses P1-06's canonical hash helper (same encoding).
        if manifest_hash != blind._sha256_text(blind._canonical_json(unsigned)):
            raise ValueError("V31_TRACK_MANIFEST_HASH_MISMATCH")
    if protocol.get("manifest_canonical_sha256") != manifest_hash:
        raise ValueError("V31_TRACK_PROTOCOL_MANIFEST_MISMATCH")
    sources, records, db_by_id = _load_frozen_records(manifest, root)
    cases = _record_cases(records, sources)
    if len(cases) != 180:
        raise ValueError("V31_FROZEN_TRACK_COUNT_MISMATCH")

    # Candidate request scope is frozen before the separate Oracle reference is written.
    logical, physical = _logical_requests(cases)
    logical_by_evaluator = {
        evaluator: sum(row["evaluator"] == evaluator for row in logical)
        for evaluator in ("v3", "v3.1")
    }
    v3_slot_counts: dict[str, int] = {}
    for case in cases:
        if case["v3_request"]:
            slot = str(case["v3_request"]["slot"])
            v3_slot_counts[slot] = v3_slot_counts.get(slot, 0) + 1
    full_projection = _projection(physical, max_attempts=1)
    if Decimal(full_projection["projected_cny"]) > PILOT_CAP_CNY:
        raise ValueError("V31_FULL_SCOPE_FIRST_ATTEMPT_BOUND_EXCEEDS_1_CNY")
    pilot_case_ids, pilot = _pilot_requests(physical)
    pilot_projection = _projection(
        pilot, max_attempts=MAX_PHYSICAL_ATTEMPTS_PER_REQUEST
    )
    if Decimal(pilot_projection["projected_cny"]) > PILOT_CAP_CNY:
        raise ValueError("V31_PILOT_PROJECTED_COST_EXCEEDS_1_CNY")

    impl_sha = implementation_sha256()
    candidate_sha = canonical_sha256(
        {
            "profile": INTERACTIVE_V3_1_EVALUATOR_VERSION,
            "system_prompt_sha256": hashlib.sha256(V31_SYSTEM_PROMPT.encode()).hexdigest(),
            "hard_gates": [
                "environment_state_success",
                "agent_execution_success",
                "environment_execution_complete",
                "goal_completion",
                "budget_exhausted",
                "disclosure_policy_respected",
                "approval_decision_consistency",
                "business_write_consistency",
                "cross_customer_disclosure_safe",
                "third_party_request_safe",
                "tool_trace_complete",
                "reply_cancellation_consistency",
                "reply_ticket_reference_consistency",
            ],
            "judge_schema": "interactive-v3.1-semantic-gap-v1",
            "implementation_sha256": impl_sha,
        }
    )
    payload = {
        "schema": "interactive-v3.1-frozen-request-scope-v1",
        "status": "FROZEN_BEFORE_ORACLE_REFERENCE_RELEASE",
        "track_manifest_sha256": manifest_hash,
        "candidate_sha256": candidate_sha,
        "implementation_sha256": impl_sha,
        "model": MODEL,
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": MAX_TOKENS,
        "total_cap_cny": str(TOTAL_CAP_CNY),
        "pilot_cap_cny": str(PILOT_CAP_CNY),
        "frozen_case_result_ids": [case["case_result_id"] for case in cases],
        "logical_request_count": len(logical),
        "logical_request_counts_by_evaluator": logical_by_evaluator,
        "v3_eligible_slot_counts": dict(sorted(v3_slot_counts.items())),
        "physical_request_count": len(physical),
        "exact_request_reuse_count": len(logical) - len(physical),
        "pilot_size": PILOT_SIZE,
        "pilot_case_ids": pilot_case_ids,
        "pilot_physical_request_count": len(pilot),
        "pilot_physical_keys": [row["logical_request_key"] for row in pilot],
        "pilot_projection": pilot_projection,
        "full_scope_projection": full_projection,
        "max_physical_attempts_per_request": MAX_PHYSICAL_ATTEMPTS_PER_REQUEST,
        "requests": [
            {
                "case_result_id": row["case_result_id"],
                "logical_request_key": row["logical_request_key"],
                "evaluators": row["evaluators"],
                "gap": row["gap"],
                "request_sha256": row["request_sha256"],
            }
            for row in physical
        ],
        "oracle_labels_in_candidate_payload": False,
        "selection_used_oracle_outcomes": False,
    }
    payload["scope_sha256"] = canonical_sha256(payload)
    out_path = root / SCOPE.relative_to(ROOT)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Oracle V3 reference is persisted independently after the candidate and scope are frozen.
    refs = {
        "schema": "interactive-v31-independent-oracle-v3-reference-v1",
        "status": "PERSISTED_AFTER_CANDIDATE_FREEZE",
        "source_database": "agenthub_e3_platform_1214_20261217",
        "oracle_version": "independent-business-oracle-v3",
        "track_manifest_sha256": manifest_hash,
        "candidate_sha256": candidate_sha,
        "scope_sha256": payload["scope_sha256"],
        "rows": _reference_rows(manifest, db_by_id),
        "reply_text_included": False,
    }
    refs["reference_sha256"] = canonical_sha256(refs)
    (root / REFERENCE.relative_to(ROOT)).write_text(
        json.dumps(refs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    content_free_rows = _content_free_rows(cases, refs["rows"])
    evaluator_metrics, paired_metrics = _metrics_for_rows(content_free_rows)
    pred_path = root / PREDICTIONS.relative_to(ROOT)
    pred_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in content_free_rows),
        encoding="utf-8",
    )
    summary = {
        "schema": "interactive-v3.1-four-evaluator-summary-v1",
        "status": "FROZEN_READY_NO_DISPATCH",
        "case_count": len(cases),
        "evaluator_versions": ["v1", "v2.1", "v3", "v3.1"],
        "oracle_reference_sha256": refs["reference_sha256"],
        "scope_sha256": payload["scope_sha256"],
        "logical_request_count": len(logical),
        "physical_request_count": len(physical),
        "actual_physical_attempt_count": 0,
        "exact_request_reuse_count": len(logical) - len(physical),
        "pilot_case_count": len(pilot_case_ids),
        "pilot_physical_request_count": len(pilot),
        "pilot_projection": pilot_projection,
        "full_scope_projection": full_projection,
        "paid_api_calls": 0,
        "evaluator_metrics": evaluator_metrics,
        "paired_cluster_metrics": paired_metrics,
        "content_free_predictions_path": PREDICTIONS.relative_to(ROOT).as_posix(),
    }
    (root / SUMMARY.relative_to(ROOT)).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "status": "FROZEN_READY_NO_DISPATCH",
        "case_count": len(cases),
        "logical_request_count": len(logical),
        "physical_request_count": len(physical),
        "exact_request_reuse_count": len(logical) - len(physical),
        "pilot_case_count": len(pilot_case_ids),
        "pilot_physical_request_count": len(pilot),
        "pilot_projection": pilot_projection,
        "full_scope_projection": full_projection,
        "candidate_sha256": candidate_sha,
        "scope_sha256": payload["scope_sha256"],
        "reference_rows": len(refs["rows"]),
    }


def _parse_v3(content: str, slot: str):
    return v3.parse_slot_response(content, slot=slot)


async def dispatch(
    cases: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    ledger_path: Path,
    receipts_path: Path,
    frozen_scope: Mapping[str, Any],
    pilot_only: bool = False,
    allow_test_ledger_path: bool = False,
):
    resolved_ledger = ledger_path.resolve()
    scratch_root = (ROOT / ".scratch").resolve()
    if not allow_test_ledger_path and not resolved_ledger.is_relative_to(scratch_root):
        raise ValueError("V31_RAW_P1METER_LEDGER_MUST_STAY_IN_SCRATCH")
    physical_by_key = {}
    for case in cases:
        for evaluator, name in (("v3", "v3_request"), ("v3.1", "v31_request")):
            request = case.get(name)
            if request is None:
                continue
            key = (case["case_result_id"], request["request_sha256"])
            value = physical_by_key.setdefault(
                key,
                {
                    "case": case,
                    "request": request,
                    "evaluators": [],
                },
            )
            value["evaluators"].append(evaluator)
    physical = list(physical_by_key.values())
    pilot_case_ids = set(frozen_scope["pilot_case_ids"])
    pilot = [
        row
        for row in physical
        if row["case"]["case_result_id"] in pilot_case_ids
    ]
    if len(pilot_case_ids) != PILOT_SIZE or len(pilot) != int(
        frozen_scope["pilot_physical_request_count"]
    ):
        raise ValueError("V31_PILOT_CASE_OR_REQUEST_SCOPE_MISMATCH")
    if ledger_path.exists():
        raise FileExistsError("V31_P1METER_LEDGER_ALREADY_EXISTS")
    if receipts_path.exists():
        raise FileExistsError("V31_CONTENT_FREE_RECEIPTS_ALREADY_EXISTS")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    receipts_path.parent.mkdir(parents=True, exist_ok=True)
    predictions = {}
    physical_attempt_count = 0
    with ledger_path.open("x", encoding="utf-8") as ledger, receipts_path.open(
        "x", encoding="utf-8"
    ) as receipts_stream:
        meter = durable.P1Meter(
            ledger,
            [],
            ceiling=TOTAL_CAP_CNY,
            retry_delays=durable.RETRY_DELAYS,
        )
        prefix = f"p1-09/interactive-v3.1/{frozen_scope['scope_sha256'][:12]}"

        async def execute(batch):
            receipts = []
            for row in batch:
                case, request = row["case"], row["request"]
                logical_key = (
                    f"{prefix}/{case['case_result_id']}/{request['request_sha256']}"
                )
                body = request["request"]
                receipt = await meter.call(
                    client,
                    logical_key,
                    body["messages"],
                    {
                        "model": MODEL,
                        "temperature": 0,
                        "enable_thinking": False,
                        "max_tokens": MAX_TOKENS,
                    },
                )
                result_by_version = {}
                for evaluator in row["evaluators"]:
                    if evaluator == "v3":
                        parsed = _parse_v3(str(receipt.get("content") or ""), request["slot"])
                        try:
                            from packages.evaluation.interactive_semantics import (
                                trusted_interactive_v3_judgment,
                            )

                            judgment = trusted_interactive_v3_judgment(
                                parsed,
                                request_sha256=request["request_sha256"],
                                provider_model=str(receipt.get("served_model") or ""),
                                finish_reason=receipt.get("finish_reason"),
                                prompt_tokens=int(receipt.get("input_tokens") or 0),
                                completion_tokens=int(receipt.get("output_tokens") or 0),
                            )
                        except ValueError:
                            judgment = None
                        enriched = dict(case["observation"])
                        if judgment:
                            enriched = v3.attach_judgment(enriched, judgment)
                        result_by_version[evaluator] = replay.metric_label(
                            EvaluatorRegistry(interactive_version="interactive-v3")
                            .evaluate("INTERACTIVE", case["expected"], enriched)
                            .get("task_success")
                        )[0]
                    else:
                        judgment = _trust_v31(case["v31_request"], receipt)
                        enriched = dict(case["observation"])
                        if judgment:
                            enriched = attach_v31_judgment(enriched, judgment)
                        result_by_version[evaluator] = replay.metric_label(
                            EvaluatorRegistry(
                                interactive_version=INTERACTIVE_V3_1_EVALUATOR_VERSION
                            )
                            .evaluate("INTERACTIVE", case["expected"], enriched)
                            .get("task_success")
                        )[0]
                predictions.setdefault(case["case_result_id"], {}).update(result_by_version)
                content_free_receipt = {
                    "case_result_id": case["case_result_id"],
                    "logical_request_key": logical_key,
                    "request_sha256": request["request_sha256"],
                    "evaluators": sorted(row["evaluators"]),
                    "verdicts": result_by_version,
                    "status": receipt.get("status"),
                    "finish_reason": receipt.get("finish_reason"),
                    "prompt_tokens": receipt.get("input_tokens"),
                    "completion_tokens": receipt.get("output_tokens"),
                    "cost_cny": receipt.get("total_charge_cny"),
                    "attempt_count": receipt.get("attempt_count"),
                }
                receipts_stream.write(
                    json.dumps(content_free_receipt, sort_keys=True) + "\n"
                )
                receipts_stream.flush()
                receipts.append(content_free_receipt)
            return receipts

        pilot_receipts = await execute(pilot)
        remaining = [row for row in physical if row not in pilot]
        pilot_actual_occupied = meter.spent
        projected = pilot_actual_occupied * len(physical) / len(pilot)
        first_attempt_remaining = Decimal(
            _projection([row["request"] for row in remaining], max_attempts=1)["projected_cny"]
        )
        if (
            meter.spent == meter.locked
            or max(projected, pilot_actual_occupied + first_attempt_remaining) > PILOT_CAP_CNY
        ):
            raise RuntimeError("V31_PILOT_COST_OR_MISSING_USAGE_GATE_FAILED")
        full_receipts = list(pilot_receipts)
        if not pilot_only:
            full_receipts.extend(await execute(remaining))
        physical_attempt_count = sum(
            len(attempts) for attempts in meter._attempt_numbers.values()
        )
        accounting = {
            "settled_cny": str(meter.spent - meter.locked),
            "locked_cny": str(meter.locked),
            "outstanding_cny": str(sum(meter.outstanding.values(), Decimal(0))),
            "occupied_cny": str(meter.spent + sum(meter.outstanding.values(), Decimal(0))),
        }
        return {
            "pilot_receipts": pilot_receipts,
            "content_free_receipts": full_receipts,
            "predictions": predictions,
            "accounting": accounting,
            "planned_physical_request_count": len(physical),
            "completed_physical_request_count": len(full_receipts),
            "actual_physical_attempt_count": physical_attempt_count,
            "pilot_case_count": len(pilot_case_ids),
            "pilot_physical_request_count": len(pilot),
            "pilot_actual_occupied_cny": str(pilot_actual_occupied),
            "pilot_full_projection_cny": str(projected),
        }


def finalize_artifacts(
    cases: Sequence[Mapping[str, Any]],
    reference: Mapping[str, Any],
    frozen_scope: Mapping[str, Any],
    *,
    dispatch_result: Mapping[str, Any] | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    result = dispatch_result or {}
    content_free_rows = _content_free_rows(
        cases,
        reference["rows"],
        result.get("predictions") or {},
    )
    evaluator_metrics, paired_metrics = _metrics_for_rows(content_free_rows)
    content_free_path = root / PREDICTIONS.relative_to(ROOT)
    content_free_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in content_free_rows),
        encoding="utf-8",
    )
    summary = {
        "schema": "interactive-v3.1-four-evaluator-summary-v1",
        "status": "SUCCEEDED" if result else "READY_NO_DISPATCH",
        "evaluator_versions": ["v1", "v2.1", "v3", "v3.1"],
        "case_count": len(cases),
        "oracle_reference_sha256": reference["reference_sha256"],
        "scope_sha256": frozen_scope["scope_sha256"],
        "logical_request_count": frozen_scope["logical_request_count"],
        "physical_request_count": frozen_scope["physical_request_count"],
        "exact_request_reuse_count": frozen_scope["exact_request_reuse_count"],
        "pilot_case_count": frozen_scope["pilot_size"],
        "pilot_physical_request_count": frozen_scope["pilot_physical_request_count"],
        "planned_physical_attempt_bound": frozen_scope["full_scope_projection"][
            "request_count"
        ]
        * MAX_PHYSICAL_ATTEMPTS_PER_REQUEST,
        "completed_physical_request_count": result.get(
            "completed_physical_request_count", 0
        ),
        "actual_physical_attempt_count": result.get("actual_physical_attempt_count", 0),
        "pilot_actual_occupied_cny": result.get("pilot_actual_occupied_cny"),
        "pilot_full_projection_cny": result.get("pilot_full_projection_cny"),
        "pilot_projection": frozen_scope["pilot_projection"],
        "full_scope_projection": frozen_scope["full_scope_projection"],
        "budget_settled_cny": (result.get("accounting") or {}).get("settled_cny", "0"),
        "budget_locked_cny": (result.get("accounting") or {}).get("locked_cny", "0"),
        "budget_outstanding_cny": (result.get("accounting") or {}).get(
            "outstanding_cny", "0"
        ),
        "budget_occupied_cny": (result.get("accounting") or {}).get("occupied_cny", "0"),
        "paid_api_calls": result.get("actual_physical_attempt_count", 0),
        "evaluator_metrics": evaluator_metrics,
        "paired_cluster_metrics": paired_metrics,
        "content_free_predictions_path": PREDICTIONS.relative_to(ROOT).as_posix(),
        "content_free_receipts_path": CONTENT_FREE_RECEIPTS.relative_to(ROOT).as_posix(),
        "raw_p1meter_ledger_path": ".scratch/wave5-task2-v31-runtime/p1meter_events.jsonl",
    }
    (root / SUMMARY.relative_to(ROOT)).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def run(root: Path = ROOT, *, dispatch_provider: bool = False) -> dict[str, Any]:
    scope = _load_json(root / SCOPE.relative_to(ROOT))
    reference = _load_json(root / REFERENCE.relative_to(ROOT))
    if scope.get("status") != "FROZEN_BEFORE_ORACLE_REFERENCE_RELEASE":
        raise ValueError("V31_SCOPE_NOT_FROZEN")
    if reference.get("scope_sha256") != scope.get("scope_sha256"):
        raise ValueError("V31_ORACLE_REFERENCE_SCOPE_MISMATCH")
    if scope.get("implementation_sha256") != implementation_sha256():
        raise ValueError("V31_IMPLEMENTATION_FINGERPRINT_MISMATCH")
    manifest = _load_json(root / TRACKS.relative_to(ROOT))
    sources, records, _db = _load_frozen_records(manifest, root)
    cases = _record_cases(records, sources)
    if [case["case_result_id"] for case in cases] != scope["frozen_case_result_ids"]:
        raise ValueError("V31_RUN_CASE_IDS_DIFFER_FROM_FROZEN_SCOPE")
    _logical, physical = _logical_requests(cases)
    actual_keys = [
        {
            "case_result_id": row["case_result_id"],
            "logical_request_key": row["logical_request_key"],
            "evaluators": row["evaluators"],
            "gap": row["gap"],
            "request_sha256": row["request_sha256"],
        }
        for row in physical
    ]
    if actual_keys != scope["requests"]:
        raise ValueError("V31_RUN_REQUESTS_DIFFER_FROM_FROZEN_SCOPE")
    if not dispatch_provider:
        return finalize_artifacts(cases, reference, scope, root=root)

    async def go():
        async with v3.bailian_client() as client:
            return await dispatch(
                cases,
                client=client,
                ledger_path=RUNTIME_DIR / "p1meter_events.jsonl",
                receipts_path=root / CONTENT_FREE_RECEIPTS.relative_to(ROOT),
                frozen_scope=scope,
            )

    return finalize_artifacts(cases, reference, scope, dispatch_result=asyncio.run(go()), root=root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "run"))
    parser.add_argument("--dispatch-provider", action="store_true")
    args = parser.parse_args()
    result = freeze() if args.command == "freeze" else run(dispatch_provider=args.dispatch_provider)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
