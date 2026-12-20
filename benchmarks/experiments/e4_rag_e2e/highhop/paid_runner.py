"""E4.8 high-hop generation-only CLI, bound to Data's frozen train scope.

All raw contexts, provider outputs and P1Meter events belong in .scratch.
Importing this module makes no provider calls.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.e4_rag_e2e import p1_05_run as prior
from benchmarks.experiments.e4_rag_e2e.formal_run import answer_metrics, evidence_metrics
from benchmarks.experiments.e4_rag_e2e.highhop.frozen_context import sha256
from benchmarks.experiments.e4_rag_e2e.p1_07_control import (
    _atomic_json,
    _atomic_jsonl,
    _FlushOnWrite,
    _read_jsonl,
    ledger_accounting,
)
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SCOPE = ROOT / "docs/reviews/evidence/exp-e48/musique-train-scope.json"
DEFAULT_TRAIN = ROOT / ".scratch/musique-official-20261218/musique_ans_v1.0_train.jsonl"
DEFAULT_WORK = ROOT / ".scratch/wave6-20261218/highhop"
CAP = Decimal("12")
PILOT_SIZE = 10
PERMITTED_MODEL = "deepseek-v4.1-flash-1214"
VARIANT_CONFIG = {
    "R1_base": {"arm": "R1", "enable_thinking": False, "max_tokens": 1024},
    "R3_base": {"arm": "R3", "enable_thinking": False, "max_tokens": 1024},
    "R6b_base": {"arm": "R6b", "enable_thinking": False, "max_tokens": 1024},
    "R6b_cot": {
        "arm": "R6b",
        "enable_thinking": False,
        "max_tokens": 1024,
        "cot_instruction": True,
    },
    "R6b_think": {"arm": "R6b", "enable_thinking": True, "max_tokens": 1536},
}
CAPTURE_ARMS = ("R1", "R3", "R6b")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def scope_cases(
    scope_path: Path, train_path: Path
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    scope = json.loads(scope_path.read_text(encoding="utf-8"))
    if scope.get("status") != "READY":
        raise ValueError("Data scope must be explicitly READY before it can be frozen")
    selected = scope.get("selected_cases")
    if not isinstance(selected, list) or not selected:
        raise ValueError("frozen scope must contain a non-empty selected_cases list")
    cases: dict[str, dict[str, Any]] = {}
    for case in selected:
        qid, hop, group = case.get("id"), case.get("hops"), case.get("group_id")
        if not isinstance(qid, str) or not qid or type(hop) is not int or hop not in (3, 4):
            raise ValueError("each selected case needs an id and 3/4-hop count")
        if not isinstance(group, str) or not group:
            raise ValueError(f"scope case {qid} is missing group_id")
        if qid in cases:
            raise ValueError(f"duplicate selected case {qid}")
        cases[qid] = {"query_id": qid, "hop": hop, "group_id": group}
    records = {}
    for row in read_jsonl(train_path):
        qid = row.get("id")
        if qid in cases:
            if (
                row.get("question_decomposition")
                and len(row["question_decomposition"]) != cases[qid]["hop"]
            ):
                raise ValueError(f"hop mismatch for selected case {qid}")
            records[qid] = row
    if set(records) != set(cases):
        raise ValueError(f"scope/source mismatch; missing {sorted(set(cases) - set(records))[:5]}")
    return {
        "scope_sha256": hashlib.sha256(scope_path.read_bytes()).hexdigest(),
        "train_sha256": hashlib.sha256(train_path.read_bytes()).hexdigest(),
        "cases": list(cases.values()),
    }, records


def validate_capture(scope: dict[str, Any], capture_path: Path) -> dict[str, dict[str, Any]]:
    selected = {row["query_id"]: row for row in scope["cases"]}
    captured: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(capture_path):
        qid, arm = row.get("query_id"), row.get("arm")
        if qid not in selected or arm not in CAPTURE_ARMS:
            raise ValueError("context capture includes an unselected query or unknown arm")
        frozen = selected[qid]
        if row.get("hop") != frozen["hop"] or row.get("group_id") != frozen["group_id"]:
            raise ValueError(f"scope binding mismatch in context capture for {qid}")
        messages, passages = row.get("messages"), row.get("ordered_passages")
        if (
            not isinstance(messages, list)
            or not messages
            or not isinstance(passages, list)
            or not passages
        ):
            raise ValueError(f"context capture is incomplete for {qid}/{arm}")
        actual_hash = sha256(messages)
        if row.get("messages_sha256") != actual_hash:
            raise ValueError(f"message SHA-256 mismatch for {qid}/{arm}")
        if row.get("ordered_passages_sha256") != sha256(passages):
            raise ValueError(f"ordered passage SHA-256 mismatch for {qid}/{arm}")
        expected_selected = [
            {
                "chunk_id": passage["chunk_id"],
                "body_sha256": hashlib.sha256(passage["body"].encode("utf-8")).hexdigest(),
            }
            for passage in passages
        ]
        if (
            row.get("selected_passages") != expected_selected
            or row.get("final_prompt_context_hash") != actual_hash
        ):
            raise ValueError(f"selected passage or final prompt hash mismatch for {qid}/{arm}")
        rendered_strings: set[str] = set()

        def collect(value: Any, found: set[str]) -> None:
            if isinstance(value, str):
                found.add(value)
                try:
                    collect(json.loads(value), found)
                except (ValueError, TypeError):
                    pass
            elif isinstance(value, dict):
                for child in value.values():
                    collect(child, found)
            elif isinstance(value, list):
                for child in value:
                    collect(child, found)

        collect(messages, rendered_strings)
        if any(not p.get("body") or p["body"] not in rendered_strings for p in passages):
            raise ValueError(f"captured passage body is not bound to exact prompt for {qid}/{arm}")
        if (qid, arm) in captured:
            raise ValueError(f"duplicate captured context for {qid}/{arm}")
        captured[(qid, arm)] = row
    required = {(qid, arm) for qid in selected for arm in CAPTURE_ARMS}
    if set(captured) != required:
        missing = sorted(required - set(captured))
        raise ValueError(
            "capture must have all three frozen arms for every selected query; "
            f"missing {missing[:5]}"
        )
    # The primary generation-only contrast shares the R6b exact prompt messages.
    return {f"{qid}/{arm}": row for (qid, arm), row in captured.items()}


def spend_projection(case_count: int, *, max_prompt_tokens: int = 7000) -> dict[str, Any]:
    """Illustrative conservative token envelope, including three capture stages."""
    capture_caps = {"R3_selection": 1024, "R6_decomposition": 256, "R6b_selection": 1024}
    caps = {**capture_caps, **{key: cfg["max_tokens"] for key, cfg in VARIANT_CONFIG.items()}}
    physical_calls = case_count * len(caps)
    attempts = physical_calls * 4
    input_cost = Decimal(max_prompt_tokens) * Decimal("2") / Decimal(1_000_000)
    output_cost = sum(Decimal(cap) * Decimal("8") / Decimal(1_000_000) for cap in caps.values())
    per_question = (input_cost * len(caps) + output_cost) * 4
    total = per_question * case_count
    return {
        "scope_questions": case_count,
        "pilot_questions": min(PILOT_SIZE, case_count),
        "physical_calls_max_including_retries": attempts,
        "max_prompt_tokens_per_call_assumption": max_prompt_tokens,
        "max_output_tokens_by_stage": caps,
        "retry_attempts": 3,
        "pricing_cny_per_million": {"input": "2", "output": "8"},
        "projected_worst_case_cny": str(total.quantize(Decimal("0.000001"))),
        "projected_one_attempt_cny": str((total / 4).quantize(Decimal("0.000001"))),
        "cap_cny": str(CAP),
        "within_cap": total <= CAP,
        "projection_note": (
            "Illustrative envelope assumes four attempts per stage. Actual pilot projection is "
            "separately reported; P1Meter enforces the ¥12 cap before every physical attempt."
        ),
    }


def e47_cost_allocation(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Count physical charges by stage, with the shared R6 context counted once."""
    settled: dict[str, Decimal] = {}
    for row in events:
        if row.get("event") in {"settle", "locked_no_retry"}:
            logical = row.get("logical_key")
            if not isinstance(logical, str):
                continue
            settled[logical] = settled.get(logical, Decimal(0)) + Decimal(str(row["cost_cny"]))
    shared = sum(
        (cost for key, cost in settled.items() if key.endswith("/R6/decompose")), Decimal(0)
    )
    by_stage: dict[str, Decimal] = defaultdict(Decimal)
    for key, cost in settled.items():
        _, _, _, arm, stage = key.split("/")
        by_stage[f"{arm}/{stage}"] += cost
    physical = sum(settled.values(), Decimal(0))
    return {
        "physical_master_total_cny": str(physical),
        "shared_decomposition_physical_cny_counted_once": str(shared),
        "physical_stage_cny": {stage: str(cost) for stage, cost in by_stage.items()},
        "allocation_rule": (
            "The R6b context is shared by base, cot and think and counted once in the master."
        ),
    }


def _strict_answer(
    receipt: dict[str, Any], *, require_evidence_chain: bool = False
) -> tuple[str, dict[str, Any]]:
    finish = receipt.get("finish_reason")
    content = receipt.get("content") or ""
    parsed = None
    valid = False
    if finish == "stop":
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            pass
        valid = (
            isinstance(parsed, dict)
            and isinstance(parsed.get("answer"), str)
            and type(parsed.get("unanswerable")) is bool
            and (not require_evidence_chain or isinstance(parsed.get("evidence_chain"), list))
            and ("evidence_chain" not in parsed or isinstance(parsed.get("evidence_chain"), list))
            and isinstance(parsed.get("cited_chunk_ids", []), list)
        )
    answer = parsed["answer"] if valid and not parsed["unanswerable"] else ""
    return answer, {
        "finish_reason": finish,
        "valid_output_schema": valid,
        "truncated": finish == "length",
    }


async def capture_e47(
    *,
    scope: dict[str, Any],
    records: dict[str, dict[str, Any]],
    work_dir: Path,
    client: httpx.AsyncClient | None = None,
    engine: Any | None = None,
    dispatch_live: bool = False,
    meter: Any | None = None,
    query_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Run the existing five-arm E4.7 local BGE/Qwen flow and privately freeze its inputs."""
    if not dispatch_live and (client is None or engine is None):
        raise RuntimeError("E4.7 provider stages require --dispatch-live")
    from benchmarks.experiments.e4_rag_e2e import p1_07_control as control
    from benchmarks.experiments.e4_rag_e2e import p1_07_per_hop_rerank as r6

    work_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = work_dir / "capture-manifest.json"
    frozen_ids = scope.get("frozen_case_ids", [c["query_id"] for c in scope["cases"]])
    manifest = {
        "schema": "e48-e47-context-capture-v1",
        "scope_sha256": scope["scope_sha256"],
        "train_sha256": scope["train_sha256"],
        "selected_case_ids": frozen_ids,
        "selected_case_count": len(frozen_ids),
        "pilot_query_ids": scope.get("pilot_query_ids", []),
        "captured_arms": list(CAPTURE_ARMS),
    }
    if manifest_path.exists():
        if json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
            raise ValueError("capture directory is already bound to another frozen scope/source")
    else:
        _atomic_json(manifest_path, manifest)
    contexts_path = work_dir / "e47-contexts.jsonl"
    contexts: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _read_jsonl(contexts_path):
        contexts[(row["query_id"], row["arm"])] = row
    ledger_path = work_dir / "master-ledger.jsonl"
    prior_events = _read_jsonl(ledger_path)
    selected_ids = (
        set(query_ids) if query_ids is not None else {c["query_id"] for c in scope["cases"]}
    )
    own_client = client is None
    if own_client:
        env = prior._env()
        base = env["AGENTHUB_RAG_BASE_URL"]
        if not _is_verified_aliyun_beijing_openai_endpoint(base):
            raise ValueError("E4.7 paid stages require verified Bailian Beijing endpoint")
        client = httpx.AsyncClient(
            base_url=base.rstrip("/") + "/",
            trust_env=False,
            timeout=120,
            transport=httpx.AsyncHTTPTransport(retries=0),
            headers={"Authorization": "Bearer " + env["AGENTHUB_RAG_API_KEY"]},
        )
    if engine is None:
        engine = control._new_local_engine()
    generation, selection = prior._validated_configs()
    lock = asyncio.Lock()
    trial_rows: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for saved in _read_jsonl(work_dir / "e47-scores.jsonl"):
        trial_rows[saved["query_id"]][saved["arm"]] = saved
    try:
        with ledger_path.open("a", encoding="utf-8", newline="\n") as stream:
            active_meter = meter or prior.P1Meter(_FlushOnWrite(stream), prior_events, ceiling=CAP)
            for case in scope["cases"]:
                qid = case["query_id"]
                if qid not in selected_ids:
                    continue
                if all((qid, arm) in contexts for arm in CAPTURE_ARMS):
                    continue
                source = records[qid]
                units = [
                    {
                        "document_id": f"{qid}::paragraph::{index}",
                        "ordinal": index,
                        "title": str(p.get("title", "")),
                        "text": str(p.get("paragraph_text", "")),
                    }
                    for index, p in enumerate(source.get("paragraphs", []))
                ]
                gold = {
                    "answers": [
                        str(source.get("answer", "")),
                        *[str(a) for a in source.get("answer_aliases", [])],
                    ],
                    "documents": list(
                        dict.fromkeys(
                            f"{qid}::paragraph::{index}"
                            for index, p in enumerate(source.get("paragraphs", []))
                            if p.get("is_supporting")
                        )
                    ),
                    "hops": case["hop"],
                }

                def save_context(row: dict[str, Any]) -> None:
                    contexts[(row["query_id"], row["arm"])] = row
                    _atomic_jsonl(contexts_path, [contexts[key] for key in sorted(contexts)])

                result_rows = await r6.execute_new_case(
                    engine=engine,
                    gpu_lock=lock,
                    meter=active_meter,
                    client=client,
                    run_id=scope["scope_sha256"][:16],
                    cohort="highhop_train",
                    query_id=qid,
                    group_id=case["group_id"],
                    question=source["question"],
                    units=units,
                    gold=gold,
                    generation=generation,
                    selection=selection,
                    arms=CAPTURE_ARMS,
                    context_capture=save_context,
                    capture_only=True,
                )
                for row in result_rows:
                    row["run_id"] = scope["scope_sha256"][:16]
                    row["cohort"] = "highhop_train"
                    safe_row = control.content_free_trial(row)
                    safe_row["run_id"] = scope["scope_sha256"][:16]
                    trial_rows.setdefault(qid, {})[row["arm"]] = safe_row
                flat = [
                    arm_row
                    for case_rows in trial_rows.values()
                    for arm_row in (
                        case_rows.values() if isinstance(case_rows, dict) else [case_rows]
                    )
                ]
                _atomic_jsonl(work_dir / "e47-scores.jsonl", flat)
                if active_meter.stopped:
                    raise RuntimeError("P1Meter suspended E4.7 capture for billing reconciliation")
    finally:
        if own_client and client is not None:
            await client.aclose()
    return {
        "status": "E47_CAPTURE_COMPLETE",
        "cases": len(trial_rows),
        "context_records": len(contexts),
        "expected_context_records": len(selected_ids) * len(CAPTURE_ARMS),
        "e47_ledger": str(ledger_path),
        "contexts": str(contexts_path),
        "budget": ledger_accounting(_read_jsonl(ledger_path)),
        "provider_calls": 0 if not dispatch_live else None,
    }


async def run_variants(
    *,
    scope: dict[str, Any],
    capture: dict[str, dict[str, Any]],
    records: dict[str, dict[str, Any]],
    work_dir: Path,
    model: str,
    client: httpx.AsyncClient,
    live: bool,
    e47_ledger_path: Path | None = None,
    meter: Any | None = None,
    query_ids: list[str] | None = None,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    events_path = e47_ledger_path or work_dir / "master-ledger.jsonl"
    raw_path = work_dir / "raw_outputs.jsonl"
    summary_path = work_dir / "summary.json"
    if not live:
        raise RuntimeError("paid dispatch is disabled without --dispatch-live")
    if (
        summary_path.exists()
        and json.loads(summary_path.read_text(encoding="utf-8")).get("status") == "SUCCEEDED"
    ):
        raise FileExistsError("successful run directory is immutable")
    rows_by_id = {
        case["query_id"]: case
        for case in scope["cases"]
        if query_ids is None or case["query_id"] in set(query_ids)
    }
    pilot_ids = list(scope.get("pilot_query_ids", []))
    manifest = {
        "schema": "e48-highhop-run-v1",
        "scope_sha256": scope["scope_sha256"],
        "train_sha256": scope["train_sha256"],
        "model": model,
        "pilot_query_ids": pilot_ids,
        "cap_cny": str(CAP),
        "variants": VARIANT_CONFIG,
        "projection": spend_projection(len(rows_by_id)),
    }
    # The actual 10-question pilot and the physical-attempt reservation
    # determine affordability. The illustrative token envelope is not a bill.
    existing = _read_jsonl(events_path)
    mode = "a" if events_path.exists() else "x"
    with events_path.open(mode, encoding="utf-8", newline="\n") as stream:
        active_meter = meter or prior.P1Meter(_FlushOnWrite(stream), existing, ceiling=CAP)
        scored_by_key = {
            (r["query_id"], r["variant"]): r for r in _read_jsonl(work_dir / "scores.jsonl")
        }
        for qid, case in rows_by_id.items():
            answer_value = records[qid].get("answer", "")
            gold_answers = (
                [answer_value]
                if isinstance(answer_value, str)
                else answer_value.get("answer", [])
                if isinstance(answer_value, dict)
                else []
            )
            if isinstance(gold_answers, str):
                gold_answers = [gold_answers]
            gold_answers.extend(records[qid].get("answer_aliases", []))
            if not gold_answers:
                raise ValueError(f"official train record {qid} has no answer annotation")
            for variant, cfg in VARIANT_CONFIG.items():
                if (qid, variant) in scored_by_key:
                    continue
                context_arm = cfg["arm"]
                context = capture[f"{qid}/{context_arm}"]
                messages = json.loads(json.dumps(context["messages"], ensure_ascii=False))
                if cfg.get("cot_instruction"):
                    messages[0]["content"] += (
                        ' Return JSON only with keys "evidence_chain", "answer", '
                        '"unanswerable", and "cited_chunk_ids". '
                        "evidence_chain is an array of concise "
                        "evidence statements grounded in the supplied passages."
                    )
                key = f"{manifest['scope_sha256'][:12]}/highhop_train/{qid}/{context_arm}/{variant}"
                config = {
                    "model": model,
                    "temperature": 0,
                    "max_tokens": cfg["max_tokens"],
                    "enable_thinking": cfg["enable_thinking"],
                }
                receipt = await active_meter.call(client, key, messages, config)
                answer, flags = _strict_answer(
                    receipt, require_evidence_chain=bool(cfg.get("cot_instruction"))
                )
                metrics = answer_metrics(answer, gold_answers)
                raw = {
                    "query_id": qid,
                    "arm": context_arm,
                    "variant": variant,
                    "context_sha256": sha256(context["messages"]),
                    "prompt_sha256": sha256(messages),
                    "provider_content": receipt.get("content"),
                    "reasoning_content": receipt.get("reasoning_content"),
                    "served_model": receipt.get("served_model"),
                    **flags,
                }
                if (qid, variant) not in scored_by_key:
                    with raw_path.open("a", encoding="utf-8", newline="\n") as out:
                        out.write(json.dumps(raw, ensure_ascii=False) + "\n")
                visible = evidence_metrics(
                    [
                        list(
                            dict.fromkeys(
                                f"{qid}::paragraph::{i}"
                                for i, p in enumerate(records[qid].get("paragraphs", []))
                                if p.get("is_supporting")
                            )
                        )
                    ],
                    context.get("visible_document_ids", []),
                )
                scored_by_key[(qid, variant)] = {
                    "run_id": manifest["scope_sha256"][:16],
                    "query_id": qid,
                    "group_id": case["group_id"],
                    "hop": case["hop"],
                    "arm": context_arm,
                    "variant": variant,
                    "answer_em": metrics["exact_match"]
                    if receipt.get("event") == "settle"
                    else None,
                    "answer_f1": metrics["token_f1"] if receipt.get("event") == "settle" else None,
                    "visible_evidence_recall": visible["best_evidence_recall"],
                    "complete_evidence_coverage": bool(visible["complete_evidence_set"]),
                    "latency_ms": receipt.get("total_latency_ms", receipt.get("latency_ms")),
                    "finish_reason": flags["finish_reason"],
                    "valid_output_schema": flags["valid_output_schema"],
                    "cost_cny": receipt.get("total_charge_cny", receipt.get("cost_cny")),
                    "prompt_tokens": receipt.get("input_tokens"),
                    "completion_tokens": receipt.get("output_tokens"),
                    "context_sha256": sha256(context["messages"]),
                    "prompt_sha256": sha256(messages),
                    "logical_key": receipt.get("logical_key"),
                    "receipt_keys": [receipt.get("receipt_key")]
                    if receipt.get("receipt_key")
                    else [],
                }
                scored = list(scored_by_key.values())
                _atomic_jsonl(work_dir / "scores.jsonl", scored)
    scored = list(scored_by_key.values())
    e47 = (
        e47_cost_allocation(_read_jsonl(e47_ledger_path))
        if e47_ledger_path and e47_ledger_path.exists()
        else None
    )
    summary = _summarize(scope, scored, manifest, events_path, e47)
    summary["status"] = "SUCCEEDED" if len(scored) == 600 else "INCOMPLETE"
    _atomic_json(summary_path, summary)
    return summary


def pilot_case_ids(cases: list[dict[str, Any]], limit: int = PILOT_SIZE) -> list[str]:
    """Take a deterministic, hop-stratified pilot, including both hops when available."""
    grouped = {hop: [row["query_id"] for row in cases if row["hop"] == hop] for hop in (3, 4)}
    n = min(limit, len(cases))
    quotas = {3: n // 2, 4: n // 2}
    if n % 2:
        quotas[3 if len(grouped[3]) >= len(grouped[4]) else 4] += 1
    for hop in (3, 4):
        quotas[hop] = min(quotas[hop], len(grouped[hop]))
    remaining = n - sum(quotas.values())
    for hop in sorted((3, 4), key=lambda h: len(grouped[h]), reverse=True):
        add = min(remaining, len(grouped[hop]) - quotas[hop])
        quotas[hop] += add
        remaining -= add
    return [qid for hop in (3, 4) for qid in grouped[hop][: quotas[hop]]]


async def run_integrated(
    *,
    scope: dict[str, Any],
    records: dict[str, dict[str, Any]],
    work_dir: Path,
    client: httpx.AsyncClient,
    engine: Any | None = None,
    dispatch_live: bool = False,
) -> dict[str, Any]:
    """One cap, one P1Meter and one ledger across five E4.7 arms plus R6b variants."""
    if not dispatch_live and (engine is None or client is None):
        raise RuntimeError(
            "offline rehearsal requires an injected fake HTTP client and local GPU engine"
        )
    work_dir.mkdir(parents=True, exist_ok=False)
    ledger_path = work_dir / "master-ledger.jsonl"
    previous = _read_jsonl(ledger_path)
    if engine is None:
        from benchmarks.experiments.e4_rag_e2e.p1_07_control import _new_local_engine

        engine = _new_local_engine()
    pilot = pilot_case_ids(scope["cases"])
    remainder = [c["query_id"] for c in scope["cases"] if c["query_id"] not in set(pilot)]
    contexts_path = work_dir / "e47-contexts.jsonl"
    full_scope = dict(
        scope, pilot_query_ids=pilot, frozen_case_ids=[case["query_id"] for case in scope["cases"]]
    )
    raw_summary: dict[str, Any] = {
        "schema": "e48-highhop-integrated-v1",
        "scope_sha256": scope["scope_sha256"],
        "train_sha256": scope["train_sha256"],
        "build_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "model": PERMITTED_MODEL,
        "temperature": 0,
        "variants": VARIANT_CONFIG,
        "pilot_query_ids": pilot,
        "remaining_query_count": len(remainder),
        "cap_cny": str(CAP),
        "status": "RUNNING_PILOT",
    }
    _atomic_json(work_dir / "manifest.json", raw_summary)
    with ledger_path.open("a", encoding="utf-8", newline="\n") as stream:
        meter = prior.P1Meter(_FlushOnWrite(stream), previous, ceiling=CAP)
        await capture_e47(
            scope=full_scope,
            records=records,
            work_dir=work_dir,
            client=client,
            engine=engine,
            dispatch_live=dispatch_live,
            meter=meter,
            query_ids=pilot,
        )
        all_capture = read_jsonl(contexts_path)
        pilot_capture_rows = [r for r in all_capture if r["query_id"] in set(pilot)]
        partial_scope = dict(
            full_scope, cases=[c for c in scope["cases"] if c["query_id"] in set(pilot)]
        )
        capture = validate_capture(partial_scope, _write_temp_jsonl(work_dir, pilot_capture_rows))
        generation = await run_variants(
            scope=partial_scope,
            capture=capture,
            records=records,
            work_dir=work_dir,
            model=PERMITTED_MODEL,
            client=client,
            live=True,
            e47_ledger_path=ledger_path,
            meter=meter,
            query_ids=pilot,
        )
        pilot_actual = meter.spent
        projection_remaining = (
            pilot_actual / Decimal(max(len(pilot), 1)) * len(remainder) * Decimal("1.05")
        )
        gate = {
            "pilot_questions": len(pilot),
            "pilot_spend_cny": str(pilot_actual),
            "remaining_questions": len(remainder),
            "remaining_projected_cny_with_5pct_reserve": str(projection_remaining),
            "projected_final_cny": str(pilot_actual + projection_remaining),
            "cap_cny": str(CAP),
            "status": "PASS"
            if pilot_actual + projection_remaining <= CAP
            else "BLOCKED_PILOT_COST_GATE",
        }
        raw_summary["pilot_cost_gate"] = gate
        raw_summary["status"] = "RUNNING_REST"
        _atomic_json(work_dir / "summary.json", raw_summary)
        if gate["status"] != "PASS":
            raw_summary["status"] = gate["status"]
            raw_summary["master_usage"] = ledger_accounting(_read_jsonl(ledger_path))
            _atomic_json(work_dir / "summary.json", raw_summary)
            return raw_summary
        if remainder:
            await capture_e47(
                scope=full_scope,
                records=records,
                work_dir=work_dir,
                client=client,
                engine=engine,
                dispatch_live=dispatch_live,
                meter=meter,
                query_ids=remainder,
            )
            all_capture = read_jsonl(contexts_path)
            capture = validate_capture(scope, contexts_path)
            generation = await run_variants(
                scope=scope,
                capture=capture,
                records=records,
                work_dir=work_dir,
                model=PERMITTED_MODEL,
                client=client,
                live=True,
                e47_ledger_path=ledger_path,
                meter=meter,
                query_ids=remainder,
            )
            completed = len(_read_jsonl(work_dir / "scores.jsonl")) == 600
        else:
            completed = False
        raw_summary.update(
            {
                "status": "SUCCEEDED" if completed else "INCOMPLETE",
                "pilot_cost_gate": gate,
                "five_arm_rows": len(_read_jsonl(work_dir / "scores.jsonl")),
                "context_records": len(all_capture),
                "master_usage": ledger_accounting(_read_jsonl(ledger_path)),
                "e47_cost_allocation": e47_cost_allocation(_read_jsonl(ledger_path)),
                "generation_summary": generation,
            }
        )
        _atomic_json(work_dir / "summary.json", raw_summary)
    return raw_summary


def _write_temp_jsonl(directory: Path, rows: list[dict[str, Any]]) -> Path:
    path = directory / "pilot-context-validation.jsonl"
    _atomic_jsonl(path, rows)
    return path


def _summarize(
    scope: dict[str, Any],
    rows: list[dict[str, Any]],
    manifest: dict[str, Any],
    events_path: Path,
    e47: dict[str, Any] | None = None,
) -> dict[str, Any]:
    by_hop: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_hop[row["hop"]].append(row)
    metrics = {}
    for hop, group in sorted(by_hop.items()):
        metrics[str(hop)] = {"n_cases": len({r["query_id"] for r in group})}
        for variant in VARIANT_CONFIG:
            selected = [r for r in group if r["variant"] == variant]
            for metric in ("answer_em", "answer_f1"):
                metrics[str(hop)][f"{variant}_{metric}"] = (
                    sum(values) / len(values)
                    if (values := [r[metric] for r in selected if r[metric] is not None])
                    else None
                )
                metrics[str(hop)][f"{variant}_{metric}_n"] = len(values)
        for variant in ("R6b_cot", "R6b_think"):
            for metric in ("answer_em", "answer_f1"):
                deltas = []
                for qid in {r["query_id"] for r in group}:
                    v = {r["variant"]: r for r in group if r["query_id"] == qid}
                    if (
                        "R6b_base" in v
                        and variant in v
                        and v[variant][metric] is not None
                        and v["R6b_base"][metric] is not None
                    ):
                        deltas.append(v[variant][metric] - v["R6b_base"][metric])
                metrics[str(hop)][f"{variant}_paired_delta_{metric}"] = (
                    sum(deltas) / len(deltas) if deltas else None
                )
                metrics[str(hop)][f"{variant}_paired_n"] = len(deltas)
    ledger = ledger_accounting(_read_jsonl(events_path)) if events_path.exists() else {}
    return {
        "schema": "e48-highhop-summary-v1",
        "scope_sha256": scope["scope_sha256"],
        "train_sha256": scope["train_sha256"],
        "model": manifest["model"],
        "planned_cases": len(scope["cases"]),
        "pilot_questions": manifest["pilot_query_ids"],
        "scored_rows": len(rows),
        "metrics_by_hop": metrics,
        "generation_usage_and_cost": ledger,
        "generation_cost_counted_once_in_master": True,
        "e47_cost_allocation": e47,
        "projection": manifest["projection"],
        "status": "RUNNING",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ("preflight", "run"):
        p = sub.add_parser(cmd)
        p.add_argument("--scope", type=Path, default=DEFAULT_SCOPE)
        p.add_argument("--train", type=Path, default=DEFAULT_TRAIN)
        p.add_argument("--contexts", type=Path, default=DEFAULT_WORK / "e47-contexts.jsonl")
        p.add_argument("--e47-ledger", type=Path, default=DEFAULT_WORK / "e47-ledger.jsonl")
        p.add_argument("--work-dir", type=Path, default=DEFAULT_WORK / "paid-run")
        p.add_argument("--model", default=PERMITTED_MODEL, choices=[PERMITTED_MODEL])
        if cmd == "run":
            p.add_argument("--dispatch-live", action="store_true")
    args = parser.parse_args()
    scope, records = scope_cases(args.scope, args.train)
    audit = json.loads(args.scope.read_text(encoding="utf-8"))
    if scope["train_sha256"] != audit["source"]["train_sha256"]:
        raise ValueError("FROZEN_TRAIN_SHA_MISMATCH")
    frozen_ids = sorted(row["query_id"] for row in scope["cases"])
    if sha256(frozen_ids) != audit["selected_ids_sorted_unique_sha256"]:
        raise ValueError("FROZEN_SELECTED_IDS_SHA_MISMATCH")
    if [sum(row["hop"] == hop for row in scope["cases"]) for hop in (3, 4)] != [60, 60]:
        raise ValueError("FROZEN_HIGHHOP_QUOTAS_MISMATCH")
    if args.command == "run":
        if not args.dispatch_live:
            parser.error("integrated paid run requires --dispatch-live")
        env = prior._env()
        base = env["AGENTHUB_RAG_BASE_URL"]
        if not _is_verified_aliyun_beijing_openai_endpoint(base):
            raise ValueError("paid run requires the verified Bailian Beijing endpoint")

        async def execute():
            async with httpx.AsyncClient(
                base_url=base.rstrip("/") + "/",
                trust_env=False,
                timeout=120,
                transport=httpx.AsyncHTTPTransport(retries=0),
                headers={"Authorization": "Bearer " + env["AGENTHUB_RAG_API_KEY"]},
            ) as client:
                return await run_integrated(
                    scope=scope,
                    records=records,
                    work_dir=args.work_dir,
                    client=client,
                    dispatch_live=True,
                )

        result = asyncio.run(execute())
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.command == "preflight":
        print(
            json.dumps(
                {
                    "status": "READY_FOR_COST_PILOT",
                    "scope_sha256": scope["scope_sha256"],
                    "train_sha256": scope["train_sha256"],
                    "cases": len(scope["cases"]),
                    "pilot_query_ids": pilot_case_ids(scope["cases"]),
                    "projection": spend_projection(len(scope["cases"])),
                    "paid_api_calls": 0,
                },
                ensure_ascii=False,
            )
        )
        return
    if not args.dispatch_live:
        parser.error("run requires --dispatch-live; preflight never dispatches")
    parser.error("unknown command")


if __name__ == "__main__":
    main()
