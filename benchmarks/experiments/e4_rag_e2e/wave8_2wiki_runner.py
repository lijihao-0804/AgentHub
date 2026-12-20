"""Wave 8 2WikiMultiHopQA R1/R3/R6b + Router-B 16-token paid collector.

Import-safe: never creates an HTTP client or dispatches provider calls on import.
All billing is enforced via P1Meter against the Wave 8 ¥15 hard cap.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from benchmarks.experiments.e4_rag_e2e import p1_05_run as prior
from benchmarks.experiments.e4_rag_e2e.highhop import paid_runner as highhop
from benchmarks.experiments.e4_rag_e2e.highhop.frozen_context import sha256
from benchmarks.experiments.e4_rag_e2e.wave8_2wiki_scope import (
    MUSIQUE_FMT_PATH,
    SCOPE_AUDIT_PATH,
)
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WORK = ROOT / ".scratch/wave8-2wiki-20261220"
MODEL = "deepseek-v4.1-flash-1214"
CAP_CNY = Decimal("15")
ARMS = ("R1", "R3", "R6b")

ROUTER_B_SYSTEM_PROMPT = (
    "You are a fast retrieval-tier router. Given a question and the Top-5 retrieved passage "
    "snippets, decide the minimum retrieval tier needed to answer accurately:\n"
    "- 1: Top-5 snippets already contain all facts to answer directly.\n"
    "- 2: Top-5 has partial evidence or distractors; need LLM passage selection over top-10.\n"
    "- 3: Complex multi-entity bridge/comparison where key bridging facts are missing from "
    "Top-5; need question decomposition plus multi-hop selection.\n"
    "Reply with ONLY a single digit: 1, 2, or 3."
)


def parse_router_b_tier(content: Any) -> int:
    if not isinstance(content, str):
        return 2
    match = re.search(r"[123]", content)
    return int(match.group(0)) if match else 2


def build_router_b_messages(question: str, r1_context: dict[str, Any]) -> list[dict[str, str]]:
    snippets = []
    for idx, p in enumerate(r1_context.get("ordered_passages", [])[:5], start=1):
        body = str(p.get("body") or "").strip().replace("\n", " ")[:220]
        snippets.append(f"[{idx}] {body}")
    user_content = f"Question: {question}\n\nTop-5 snippets:\n" + "\n".join(snippets)
    return [
        {"role": "system", "content": ROUTER_B_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def load_split_scope(
    split: str,
    audit_path: Path = SCOPE_AUDIT_PATH,
    musique_fmt_path: Path = MUSIQUE_FMT_PATH,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    if not audit.get("zero_overlap_audit", {}).get("passed"):
        raise ValueError("2Wiki scope audit did not pass zero-overlap check")
    sp = audit["splits"][split]
    qids = list(sp["query_ids"])
    qid_set = set(qids)
    records: dict[str, dict[str, Any]] = {}
    for line in musique_fmt_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["id"] in qid_set:
            records[row["id"]] = row
    if set(records) != qid_set:
        raise ValueError(f"split {split} missing records in {musique_fmt_path}")
    cases = [
        {
            "query_id": qid,
            "hop": int(records[qid]["hop"]),
            "group_id": str(records[qid]["group_id"]),
        }
        for qid in qids
    ]
    pilot_ids = sp.get("pilot_query_ids") or (
        [c["query_id"] for c in cases if c["hop"] == 2][:5]
        + [c["query_id"] for c in cases if c["hop"] == 4][:5]
    )
    return {
        "scope_sha256": hashlib.sha256(audit_path.read_bytes()).hexdigest(),
        "train_sha256": hashlib.sha256(musique_fmt_path.read_bytes()).hexdigest(),
        "cases": cases,
        "frozen_case_ids": qids,
        "pilot_query_ids": pilot_ids,
        "split": split,
    }, records


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


async def run_split(
    *,
    split: str,
    work_root: Path,
    pilot_only: bool = False,
    cap_cny: Decimal = CAP_CNY,
) -> dict[str, Any]:
    for k, v in dotenv_values(ROOT / ".env").items():
        if v is not None:
            os.environ.setdefault(k, v)
    base = os.environ.get("AGENTHUB_RAG_BASE_URL", "")
    key = os.environ.get("AGENTHUB_RAG_API_KEY", "")
    if not key or not _is_verified_aliyun_beijing_openai_endpoint(base):
        raise ValueError("verified Bailian Beijing endpoint and API key required")

    scope, records = load_split_scope(split)
    split_dir = work_root / f"split-{split}"
    split_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = work_root / "wave8-master-attempts.jsonl"
    prior_events = _read_jsonl(ledger_path)

    target_qids = (
        list(scope["pilot_query_ids"]) if pilot_only else [c["query_id"] for c in scope["cases"]]
    )
    scores_path = split_dir / "scores.jsonl"
    router_b_path = split_dir / "router_b.jsonl"
    done_scores = {(r["query_id"], r["arm"]) for r in _read_jsonl(scores_path)}
    done_rb = {r["query_id"] for r in _read_jsonl(router_b_path)}

    async with httpx.AsyncClient(
        base_url=base.rstrip("/") + "/",
        trust_env=False,
        timeout=120,
        transport=httpx.AsyncHTTPTransport(retries=0),
        headers={"Authorization": "Bearer " + key},
    ) as client:
        meter = prior.P1Meter(
            highhop._FlushOnWrite(ledger_path.open("a", encoding="utf-8", newline="\n")),
            prior_events,
            ceiling=cap_cny,
        )
        # 1. Capture frozen R1/R3/R6b contexts via existing local BGE + Qwen3-Rerank pipeline
        await highhop.capture_e47(
            scope=scope,
            records=records,
            work_dir=split_dir,
            client=client,
            engine=None,
            dispatch_live=True,
            meter=meter,
            query_ids=target_qids,
        )
        ctxs = {
            (c["query_id"], c["arm"]): c
            for c in _read_jsonl(split_dir / "e47-contexts.jsonl")
        }

        # 2. Generate R1, R3, R6b answers + Router B 16-token predictions
        for qid in target_qids:
            rec = records[qid]
            gold = [str(rec.get("answer", "")), *[str(x) for x in rec.get("answer_aliases", [])]]
            for arm in ARMS:
                if (qid, arm) in done_scores:
                    continue
                ctx = ctxs[(qid, arm)]
                cfg = {
                    "model": MODEL,
                    "temperature": 0,
                    "max_tokens": 1024,
                    "enable_thinking": False,
                }
                receipt = await meter.call(
                    client, f"wave8/{split}/{qid}/{arm}/answer", ctx["messages"], cfg
                )
                answer, flags = highhop._strict_answer(receipt)
                metrics = highhop.prior.answer_metrics(answer, gold)
                row = {
                    "split": split,
                    "query_id": qid,
                    "group_id": rec["group_id"],
                    "hop": int(rec["hop"]),
                    "type": rec["type"],
                    "arm": arm,
                    "context_sha256": sha256(ctx["messages"]),
                    "answer_em": metrics["exact_match"],
                    "answer_f1": metrics["token_f1"],
                    **flags,
                    "latency_ms": receipt.get("latency_ms"),
                    "input_tokens": receipt.get("input_tokens"),
                    "output_tokens": receipt.get("output_tokens"),
                    "cost_cny": receipt.get("total_charge_cny", receipt.get("cost_cny")),
                    "logical_key": receipt.get("logical_key"),
                }
                _append_jsonl(scores_path, row)
                done_scores.add((qid, arm))

            if qid not in done_rb:
                r1_ctx = ctxs[(qid, "R1")]
                rb_msgs = build_router_b_messages(rec["question"], r1_ctx)
                rb_cfg = {
                    "model": MODEL,
                    "temperature": 0,
                    "max_tokens": 16,
                    "enable_thinking": False,
                }
                rb_receipt = await meter.call(
                    client, f"wave8/{split}/{qid}/router_b/route", rb_msgs, rb_cfg
                )
                tier = parse_router_b_tier(rb_receipt.get("content"))
                rb_row = {
                    "split": split,
                    "query_id": qid,
                    "hop": int(rec["hop"]),
                    "raw_content": rb_receipt.get("content"),
                    "predicted_tier": tier,
                    "predicted_arm": {1: "R1", 2: "R3", 3: "R6b"}[tier],
                    "latency_ms": rb_receipt.get("latency_ms"),
                    "input_tokens": rb_receipt.get("input_tokens"),
                    "output_tokens": rb_receipt.get("output_tokens"),
                    "cost_cny": rb_receipt.get("total_charge_cny", rb_receipt.get("cost_cny")),
                    "logical_key": rb_receipt.get("logical_key"),
                }
                _append_jsonl(router_b_path, rb_row)
                done_rb.add(qid)

    summary = {
        "split": split,
        "pilot_only": pilot_only,
        "target_cases": len(target_qids),
        "scored_rows": len(done_scores),
        "router_b_rows": len(done_rb),
        "master_spent_cny": str(meter.spent),
        "cap_cny": str(cap_cny),
    }
    (split_dir / ("pilot_summary.json" if pilot_only else "summary.json")).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--split", choices=("dev", "independent"), required=True)
    p.add_argument("--pilot-only", action="store_true")
    p.add_argument("--work-root", type=Path, default=DEFAULT_WORK)
    p.add_argument("--cap-cny", type=Decimal, default=CAP_CNY)
    args = p.parse_args()
    res = asyncio.run(
        run_split(
            split=args.split,
            work_root=args.work_root,
            pilot_only=args.pilot_only,
            cap_cny=args.cap_cny,
        )
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
