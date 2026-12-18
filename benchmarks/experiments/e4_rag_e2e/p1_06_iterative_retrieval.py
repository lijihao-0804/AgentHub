"""Run fresh and retrospective E4.6 cohorts with a pilot prefix and durable call ledger."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import uuid4

import httpx

from benchmarks.experiments.e4_rag_e2e import formal_run as formal
from benchmarks.experiments.e4_rag_e2e import p1_05_run as prior
from benchmarks.experiments.e4_rag_e2e.p1_06_retrieval import (
    IterativeRetrieval,
    merge_candidates,
    retrieval,
    rewrite_messages,
)
from benchmarks.experiments.e4_rag_e2e.p1_06_scope import OUTPUT as SCOPE
from benchmarks.experiments.e4_rag_e2e.p1_06_scope import build_scope, e45

ARMS = ("R1", "R3", "R5")
COHORTS = ("historical_diagnosis", "fresh_confirmation")
CAP = Decimal(10)
OUTPUT = e45.ROOT / ".scratch" / "overnight-20261218-3" / "e46"


def _content(receipt):
    if receipt["event"] == "settle" and receipt.get("finish_reason") == "stop":
        return receipt.get("content", "")
    return ""


def _rewrite(receipt, original):
    value = formal._decode(_content(receipt)).get("query")
    if isinstance(value, str) and 0 < len(value.strip()) <= 300 and "\n" not in value:
        if value.strip().casefold() != original.strip().casefold():
            return value.strip()
    return None


def _initial(engine, question, chunks):
    vectors = engine.encode(chunks)
    dense = engine.recall(question, chunks, vectors)
    return vectors, dense, engine.rerank(question, dense)


def _iterate(engine, question, followup, chunks, vectors, dense):
    second = engine.recall(followup, chunks, vectors)
    merged = merge_candidates(dense, second)
    return engine.rerank(question, merged)


def _stage(receipt):
    return {
        "status": receipt.get("status", receipt["event"]),
        "settled": receipt["event"] == "settle",
        "prompt_tokens": receipt.get("input_tokens"),
        "completion_tokens": receipt.get("output_tokens"),
        "finish_reason": receipt.get("finish_reason"),
        "latency_ms": receipt.get("total_latency_ms", receipt.get("latency_ms")),
        "occupied_cny": receipt.get("total_charge_cny", receipt["cost_cny"]),
        "attempt_count": receipt.get("attempt_count"),
    }


async def execute_case(
    *, engine, gpu_lock, meter, client, key, query_id, group_id,
    question, units, gold, generation, selection,
):
    chunks = retrieval.make_chunks(units)
    started = perf_counter()
    async with gpu_lock:
        vectors, dense, initial = await asyncio.to_thread(_initial, engine, question, chunks)
    initial_ms = (perf_counter() - started) * 1000
    documents_by_id = {chunk["chunk_id"]: chunk["document_id"] for chunk in chunks}
    rows = []
    for arm in ARMS:
        started = perf_counter()
        stages = {}
        ranked = initial
        prefix = f"{key}/{query_id}/{arm}"
        followup = None
        if arm == "R5":
            rewrite = await meter.call(
                client, f"{prefix}/rewrite", rewrite_messages(question, initial),
                dict(generation, max_tokens=256),
            )
            stages["rewrite"] = _stage(rewrite)
            followup = _rewrite(rewrite, question)
            if followup:
                async with gpu_lock:
                    ranked = await asyncio.to_thread(
                        _iterate, engine, question, followup, chunks, vectors, dense
                    )
        if arm in ("R3", "R5"):
            selector = await meter.call(
                client, f"{prefix}/selection", formal._selector_messages(question, ranked),
                selection,
            )
            stages["selection"] = _stage(selector)
            selected, selector_valid = formal._selection(_content(selector), ranked)
        else:
            selected, selector_valid = ranked[:5], None
        ordered = [dict(chunk, rerank_score=float(-i)) for i, chunk in enumerate(selected)]
        prepared = await formal._prepare_arm(query=question, ranked=ordered, units=units)
        answer = await meter.call(client, f"{prefix}/answer", prepared["messages"], generation)
        stages["answer"] = _stage(answer)
        parsed = formal._decode(_content(answer))
        valid = isinstance(parsed.get("answer"), str) and type(parsed.get("unanswerable")) is bool
        prediction = parsed["answer"] if valid and not parsed["unanswerable"] else ""
        metrics = formal.answer_metrics(prediction, gold["answers"])
        docs = [documents_by_id[chunk_id] for chunk_id in prepared["admitted_chunk_ids"]]
        evidence = formal.evidence_metrics([gold["documents"]], list(dict.fromkeys(docs)))
        pool = formal.evidence_metrics(
            [gold["documents"]], list(dict.fromkeys(chunk["document_id"] for chunk in ranked))
        )
        scored = stages["answer"]["settled"]
        occupied = sum(Decimal(stage["occupied_cny"]) for stage in stages.values())
        rows.append({
            "query_id": query_id, "group_id": group_id, "arm": arm, "hop": gold["hops"],
            "answer_f1": metrics["token_f1"] if scored else None,
            "answer_em": metrics["exact_match"] if scored else None,
            "visible_evidence_recall": evidence["best_evidence_recall"],
            "complete_evidence_coverage": evidence["complete_evidence_set"],
            "pool_evidence_recall": pool["best_evidence_recall"],
            "pool_complete_evidence": pool["complete_evidence_set"],
            "selector_valid": selector_valid, "rewritten": bool(followup),
            "latency_ms": round(initial_ms + (perf_counter() - started) * 1000, 2),
            "cost_cny": str(occupied), "stages": stages,
        })
    return rows


def summarize(rows):
    def view(selected):
        out = {}
        for arm in ARMS:
            values = [row for row in selected if row["arm"] == arm]
            if not values:
                continue
            out[arm] = {
                "trials": len(values),
                "scored_answers": sum(row["answer_f1"] is not None for row in values),
                **{
                    field: prior._mean([row[field] for row in values if row[field] is not None])
                    for field in (
                        "answer_em", "answer_f1", "visible_evidence_recall",
                        "complete_evidence_coverage", "pool_evidence_recall",
                        "pool_complete_evidence",
                    )
                },
                "cost_per_question_cny": str(mean(Decimal(row["cost_cny"]) for row in values)),
                "p95_latency_ms": prior._nearest_rank([row["latency_ms"] for row in values], 0.95),
                "selector_fallbacks": sum(row["selector_valid"] is False for row in values),
                "rewrite_successes": sum(row["rewritten"] for row in values),
            }
        paired = {}
        for control in ("R3", "R1"):
            indexed = {(row["query_id"], row["arm"]): row for row in selected}
            differences = []
            costs = []
            for row in selected:
                if row["arm"] != "R5":
                    continue
                old = indexed.get((row["query_id"], control))
                if old is None:
                    continue
                costs.append(Decimal(row["cost_cny"]) - Decimal(old["cost_cny"]))
                if row["answer_f1"] is not None and old["answer_f1"] is not None:
                    differences.append({
                        "group_id": row["group_id"],
                        "delta": row["answer_f1"] - old["answer_f1"],
                    })
            paired[f"R5-{control}"] = {
                "pairs": len(differences),
                "groups": len({row["group_id"] for row in differences}),
                "delta_f1": prior._mean([row["delta"] for row in differences]),
                "bootstrap_95_ci": prior._cluster_mean_ci(
                    differences, "delta", samples=10_000, seed=20261218
                ),
                "extra_cost_per_question_cny": str(mean(costs)) if costs else None,
            }
        return {"arms": out, "paired": paired}

    return {"overall": view(rows), "by_hop": {
        str(hops): view([row for row in rows if row["hop"] == hops])
        for hops in sorted({row["hop"] for row in rows})
    }}


def budget_totals(ledger_path):
    events = prior._read_jsonl(ledger_path)

    def totals(rows):
        issued = [row for row in rows if row["event"] == "reserve"]
        settled = [row for row in rows if row["event"] == "settle"]
        locked = [row for row in rows if row["event"] == "locked_no_retry"]
        finalized = {row["key"] for row in settled + locked}
        pending = [row for row in issued if row["key"] not in finalized]
        actual = sum((Decimal(row["cost_cny"]) for row in settled), Decimal())
        hold = sum((Decimal(row["cost_cny"]) for row in locked), Decimal())
        hold += sum((Decimal(row["amount"]) for row in pending), Decimal())
        return {
            "reserved_attempts": len(issued),
            "settled_attempts": len(settled),
            "locked_attempts": len(locked),
            "pending_reservations": len(pending),
            "http_statuses_locked": dict(Counter(str(row.get("status")) for row in locked)),
            "prompt_tokens": sum(row["input_tokens"] for row in settled),
            "completion_tokens": sum(row["output_tokens"] for row in settled),
            "settled_usage_cost_cny": str(actual),
            "locked_unconfirmed_cost_cny": str(hold),
            "occupied_cny": str(actual + hold),
        }

    return {
        "total": totals(events),
        "by_cohort": {
            cohort: totals([
                row for row in events if cohort in row.get("logical_key", row["key"]).split("/")
            ])
            for cohort in COHORTS
        },
    }


def _mark_blocked(summary, exc):
    """Persist a terminal state when any runner operation exits unexpectedly."""
    summary["status"] = "BLOCKED"
    for stats in summary["cohorts"].values():
        if stats["status"] == "RUNNING":
            stats.update(status="BLOCKED", error=type(exc).__name__)


async def run(output, data_dir, *, engine_factory=IterativeRetrieval):
    scope = build_scope(data_dir)
    expected = json.loads(SCOPE.read_text(encoding="utf-8"))
    if json.loads(json.dumps(scope)) != expected:
        raise ValueError("E4.6 scope must match the frozen audit record")
    env = formal._env()
    base = env["AGENTHUB_RAG_BASE_URL"]
    if not formal._is_verified_aliyun_beijing_openai_endpoint(base):
        raise ValueError("E4.6 requires the verified Bailian Beijing endpoint")
    generation, selection = prior._validated_configs()
    queries, units = retrieval.load_unlabelled_cases(data_dir)
    ids = {query_id for cohort in COHORTS for query_id in scope[cohort]["query_ids"]}
    gold = formal._load_scoring_data(data_dir / e45.SOURCE_FILENAME, ids)
    engine = engine_factory(hf_cache=e45.DEFAULT_HF_CACHE, qwen_dir=e45.DEFAULT_QWEN_DIR)
    output.mkdir(parents=True, exist_ok=False)
    run_id = str(uuid4())
    ledger_path = output / "ledger.jsonl"
    summary = {
        "run_id": run_id, "build_sha": prior._git_build_sha(),
        "status": "RUNNING", "provider_generation": generation, "provider_selection": selection,
        "rewrite_max_tokens": 256, "cap_cny": str(CAP),
        "source_sha256": scope["source_sha256"], "bge_revision": engine.bge_revision,
        "qwen_weights_sha256": engine.qwen_weights_sha256,
        "cohorts": {cohort: {"status": "NOT_RUN"} for cohort in COHORTS},
    }
    prior._write_json(output / "summary.json", summary)
    gpu_lock = asyncio.Lock()
    try:
        async with httpx.AsyncClient(
            base_url=base.rstrip("/") + "/", trust_env=False, timeout=120,
            headers={"Authorization": "Bearer " + env["AGENTHUB_RAG_API_KEY"]},
        ) as client:
            with ledger_path.open("x", encoding="utf-8") as ledger:
                meter = prior.P1Meter(ledger, [], ceiling=CAP)
                for cohort in COHORTS:
                    selected = scope[cohort]
                    query_ids, pilot_ids = selected["query_ids"], selected["pilot_query_ids"]
                    key = f"{run_id}/{cohort}"
                    rows = []

                    async def one(
                        query_id, *, prefix=key, groups=selected["support_group_by_query"]
                    ):
                        return await execute_case(
                            engine=engine, gpu_lock=gpu_lock, meter=meter, client=client,
                            key=prefix, query_id=query_id,
                            group_id=groups[query_id],
                            question=queries[query_id]["query"], units=units[query_id],
                            gold=gold[query_id], generation=generation, selection=selection,
                        )

                    stats = summary["cohorts"][cohort] = {"status": "RUNNING"}
                    start_cost = meter.spent
                    remainder = [q for q in query_ids if q not in set(pilot_ids)]
                    if cohort == "fresh_confirmation":
                        exposure = OUTPUT.parent / "e46-fresh-confirmation-exposure.json"
                        with exposure.open("x", encoding="utf-8") as stream:
                            json.dump({
                                "run_id": run_id,
                                "scope_query_ids_sha256": selected["query_ids_sha256"],
                                "build_sha": summary["build_sha"],
                            }, stream)
                        stats["exposure_claimed"] = True
                    with (output / f"{cohort}-scores.jsonl").open("x", encoding="utf-8") as scores:
                        for stage, order in (("pilot", pilot_ids), ("remainder", remainder)):
                            for offset in range(0, len(order), 4):
                                calls = [one(q) for q in order[offset:offset + 4]]
                                results = await asyncio.gather(*calls, return_exceptions=True)
                                for result in results:
                                    if isinstance(result, BaseException):
                                        continue
                                    for row in result:
                                        scores.write(json.dumps(row, ensure_ascii=False) + "\n")
                                    scores.flush()
                                    rows.extend(result)
                                for result in results:
                                    if isinstance(result, BaseException):
                                        stats.update(
                                            summarize(rows), scored_questions=len(rows) // len(ARMS)
                                        )
                                        raise result
                            if stage == "pilot":
                                pilot_cost = meter.spent - start_cost
                                projection = pilot_cost * len(query_ids) / len(pilot_ids)
                                stats["pilot"] = {
                                    "questions": len(pilot_ids), "occupied_cny": str(pilot_cost),
                                    "projected_cny": str(projection), "prior_cny": str(start_cost),
                                    "pass": bool(0 < projection <= CAP - start_cost),
                                }
                                if not stats["pilot"]["pass"]:
                                    stats["status"] = "BLOCKED_PILOT_COST"
                                    break
                    stats.update(
                        summarize(rows), scored_questions=len(rows) // len(ARMS),
                        occupied_cny=str(meter.spent - start_cost),
                    )
                    if stats["status"] == "RUNNING":
                        stats["status"] = "SUCCEEDED"
                    prior._write_json(output / "summary.json", summary)
        summary["status"] = (
            "SUCCEEDED" if all(s["status"] == "SUCCEEDED" for s in summary["cohorts"].values())
            else "BLOCKED"
        )
        return summary
    except BaseException as exc:
        _mark_blocked(summary, exc)
        raise
    finally:
        if ledger_path.exists():
            summary["budget"] = budget_totals(ledger_path)
        prior._write_json(output / "summary.json", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--data-dir", type=Path, default=e45.DEFAULT_DATA_DIR)
    args = parser.parse_args()
    result = asyncio.run(run(args.output, args.data_dir))
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] != "SUCCEEDED":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
