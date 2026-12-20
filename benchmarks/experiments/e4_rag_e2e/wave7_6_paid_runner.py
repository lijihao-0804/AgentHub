"""Wave 7.6 7C-bis four-arm paid runner.

The module is deliberately import-safe: importing it never creates an HTTP
client and never dispatches a provider request.  ``preflight`` is offline;
``run --dispatch-live`` is the only path that can call Bailian.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any

import httpx

from benchmarks.experiments.e4_rag_e2e import formal_run
from benchmarks.experiments.e4_rag_e2e.highhop import paid_runner as highhop_paid_runner
from benchmarks.experiments.e4_rag_e2e.highhop.frozen_context import sha256
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCOPE = ROOT / "docs/reviews/evidence/exp-e49/tier3_23hop_bis_scope.json"
DEFAULT_TRAIN = ROOT / ".scratch/musique-official-20261218/musique_ans_v1.0_train.jsonl"
DEFAULT_WORK = ROOT / ".scratch/wave7.6-20261219/7c-bis"
MODEL = "deepseek-v4.1-flash-1214"
ARMS = ("R1", "R3", "R6b", "R_tier3")
CAPTURE_ARMS = ("R1", "R3", "R6b")
VARIANT_CONFIG = {
    "R1": highhop_paid_runner.VARIANT_CONFIG["R1_base"],
    "R3": highhop_paid_runner.VARIANT_CONFIG["R3_base"],
    "R6b": highhop_paid_runner.VARIANT_CONFIG["R6b_base"],
    "R_tier3": highhop_paid_runner.VARIANT_CONFIG["R3_base"],
}
PILOT_SIZE = 10
CAP_CNY = Decimal("7")
PRICING = {"input_cny_per_million_tokens": "2", "output_cny_per_million_tokens": "8"}
HISTORICAL_R41 = ROOT / "docs/reviews/evidence/exp-e45/p1_05_formal_100.json"


def _atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(dict(row), ensure_ascii=False) + "\n")


def _train_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_bis_scope(
    scope_path: Path, train_path: Path
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Validate the frozen 60x2/60x3 graph and bind exact official records."""
    raw = json.loads(scope_path.read_text(encoding="utf-8"))
    if raw.get("status") != "FROZEN_OFFLINE_NO_PROVIDER_DISPATCH":
        raise ValueError("bis scope is not the frozen offline scope")
    cohort = raw.get("cohort", {})
    by_hop = cohort.get("query_ids_by_hop", {})
    ids2, ids3 = by_hop.get("2", []), by_hop.get("3", [])
    if len(ids2) != 60 or len(ids3) != 60 or len(set(ids2 + ids3)) != 120:
        raise ValueError("bis scope must contain exactly 60 two-hop and 60 three-hop IDs")
    if cohort.get("query_ids") != ids2 + ids3:
        raise ValueError("query_ids must preserve the frozen hop order")
    actual_sha = _train_sha(train_path)
    if actual_sha != raw.get("source", {}).get("train_sha256"):
        raise ValueError("official train SHA-256 does not match frozen scope")
    wanted = {qid: 2 for qid in ids2} | {qid: 3 for qid in ids3}
    records: dict[str, dict[str, Any]] = {}
    for row in _read_jsonl(train_path):
        qid = row.get("id")
        if qid in wanted:
            records[qid] = row
    if set(records) != set(wanted):
        raise ValueError("frozen bis scope/source mismatch")
    cases = [{"query_id": qid, "hop": hop, "group_id": qid} for qid, hop in wanted.items()]
    return {
        "schema": "wave7.6-7c-bis-scope-v1",
        "scope_sha256": _train_sha(scope_path),
        "train_sha256": actual_sha,
        "cases": cases,
        "pilot_query_ids": pilot_case_ids(cases),
        "source_protocol": raw["protocol"],
    }, records


def pilot_case_ids(cases: Sequence[Mapping[str, Any]], limit: int = PILOT_SIZE) -> list[str]:
    """Deterministic balanced pilot, retaining frozen source order."""
    chosen: list[str] = []
    for hop in (2, 3):
        chosen.extend([str(c["query_id"]) for c in cases if c["hop"] == hop][: limit // 2])
    if len(chosen) < min(limit, len(cases)):
        chosen.extend(str(c["query_id"]) for c in cases if c["query_id"] not in chosen)
    return chosen[: min(limit, len(cases))]


def validate_contexts(
    scope: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], dict[str, Any]]:
    expected = {(c["query_id"], arm) for c in scope["cases"] for arm in ARMS}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    case_map = {c["query_id"]: c for c in scope["cases"]}
    for row in rows:
        key = (row.get("query_id"), row.get("arm"))
        if key not in expected or key in found:
            raise ValueError(f"unexpected or duplicate context {key}")
        case = case_map[key[0]]
        if row.get("hop") != case["hop"] or row.get("group_id") != case["group_id"]:
            raise ValueError(f"context scope mismatch for {key}")
        messages, passages = row.get("messages"), row.get("ordered_passages")
        if (
            not isinstance(messages, list)
            or not messages
            or not isinstance(passages, list)
            or not passages
        ):
            raise ValueError(f"incomplete context for {key}")
        if row.get("messages_sha256") != sha256(messages):
            raise ValueError(f"message hash mismatch for {key}")
        if row.get("ordered_passages_sha256") != sha256(passages):
            raise ValueError(f"passage hash mismatch for {key}")
        found[key] = dict(row)
    if set(found) != expected:
        raise ValueError(
            f"contexts must cover all four arms; missing {sorted(expected - set(found))[:3]}"
        )
    return found


def validate_capture_contexts(
    scope: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """Validate the three frozen capture arms and alias tier3 to frozen R3.

    ``R_tier3`` is a generation arm backed by the R3 frozen context. It is an
    alias, not an additional capture and must never be fabricated as a new
    context row.
    """
    expected = {(c["query_id"], arm) for c in scope["cases"] for arm in CAPTURE_ARMS}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    case_map = {c["query_id"]: c for c in scope["cases"]}
    for row in rows:
        key = (row.get("query_id"), row.get("arm"))
        if key not in expected or key in found:
            raise ValueError(f"unexpected or duplicate capture context {key}")
        case = case_map[key[0]]
        messages, passages = row.get("messages"), row.get("ordered_passages")
        if (
            row.get("hop") != case["hop"]
            or row.get("group_id") != case["group_id"]
            or not isinstance(messages, list)
            or not messages
            or not isinstance(passages, list)
            or not passages
            or row.get("messages_sha256") != sha256(messages)
            or row.get("ordered_passages_sha256") != sha256(passages)
        ):
            raise ValueError(f"capture context mismatch for {key}")
        found[key] = dict(row)
    if set(found) != expected:
        raise ValueError(
            f"capture must cover three frozen arms; missing {sorted(expected - set(found))[:3]}"
        )
    for case in scope["cases"]:
        found[(case["query_id"], "R_tier3")] = found[(case["query_id"], "R3")]
    return found


def normalize_contexts(
    scope: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """Accept either a complete four-key package or the frozen three-arm capture."""
    arms = {row.get("arm") for row in rows}
    if "R_tier3" in arms:
        return validate_contexts(scope, rows)
    return validate_capture_contexts(scope, rows)


def _cost(prompt_tokens: int, completion_tokens: int) -> Decimal:
    return (
        Decimal(prompt_tokens) * Decimal("2") + Decimal(completion_tokens) * Decimal("8")
    ) / Decimal(1_000_000)


class Bailian1214Adapter:
    """Strict OpenAI-compatible Bailian Beijing 1214 adapter."""

    def __init__(self, client: httpx.AsyncClient, *, model: str = MODEL) -> None:
        self.client, self.model = client, model

    async def complete(
        self, messages: list[dict[str, Any]], *, max_tokens: int = 1024
    ) -> dict[str, Any]:
        response = await self.client.post(
            "chat/completions",
            json={
                "model": self.model,
                "temperature": 0,
                "enable_thinking": False,
                "max_tokens": max_tokens,
                "messages": messages,
            },
        )
        payload = response.json()
        if not 200 <= response.status_code < 300:
            raise httpx.HTTPStatusError(
                "Bailian request failed", request=response.request, response=response
            )
        try:
            choice = payload["choices"][0]
            usage = payload["usage"]
            prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
            finish = choice["finish_reason"]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("Bailian response lacks frozen usage/finish contract") from exc
        if type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0:
            raise ValueError("Bailian usage must be non-negative integers")
        if payload.get("model") != self.model:
            raise ValueError("Bailian served model differs from frozen 1214 model")
        return {
            "content": content,
            "finish_reason": finish,
            "input_tokens": prompt,
            "output_tokens": completion,
            "served_model": payload["model"],
        }


class DurableAttemptLedger:
    """Append-only per-attempt accounting with conservative reservations."""

    def __init__(self, path: Path, *, cap: Decimal = CAP_CNY) -> None:
        self.path, self.cap = path, cap
        self.events = _read_jsonl(path)
        self.spent = sum(
            (
                Decimal(str(r.get("cost_cny", "0")))
                for r in self.events
                if r.get("event") in {"settle", "locked_no_retry"}
            ),
            Decimal(0),
        )

    def _append(self, row: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.events.append(row)

    async def call(
        self,
        adapter: Bailian1214Adapter,
        logical_key: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 1024,
    ) -> dict[str, Any]:
        bound = _cost(len(json.dumps(messages, ensure_ascii=False).encode()) + 2048, max_tokens)
        attempt = 0
        while True:
            if self.spent + bound > self.cap:
                raise RuntimeError("pilot/cumulative CNY cap would be exceeded before dispatch")
            attempt_key = f"{logical_key}#attempt={attempt}"
            self._append(
                {
                    "event": "reserve",
                    "attempt_key": attempt_key,
                    "logical_key": logical_key,
                    "attempt": attempt,
                    "reserved_cny": str(bound),
                }
            )
            started = perf_counter()
            try:
                receipt = await adapter.complete(messages, max_tokens=max_tokens)
            except (httpx.HTTPError, ValueError) as exc:
                latency = round((perf_counter() - started) * 1000, 2)
                self._append(
                    {
                        "event": "locked_no_retry",
                        "attempt_key": attempt_key,
                        "logical_key": logical_key,
                        "attempt": attempt,
                        "cost_cny": str(bound),
                        "latency_ms": latency,
                        "finish_reason": None,
                        "error": type(exc).__name__,
                    }
                )
                self.spent += bound
                raise
            latency = round((perf_counter() - started) * 1000, 2)
            charge = _cost(receipt["input_tokens"], receipt["output_tokens"])
            if charge > bound:
                self._append(
                    {
                        "event": "locked_no_retry",
                        "attempt_key": attempt_key,
                        "logical_key": logical_key,
                        "attempt": attempt,
                        "cost_cny": str(bound),
                        "latency_ms": latency,
                        "finish_reason": receipt["finish_reason"],
                        "error": "BILLING_BOUND_EXCEEDED",
                    }
                )
                self.spent += bound
                raise RuntimeError("Bailian usage exceeded reserved billing bound")
            row = {
                "event": "settle",
                "attempt_key": attempt_key,
                "logical_key": logical_key,
                "attempt": attempt,
                "cost_cny": str(charge),
                "latency_ms": latency,
                "finish_reason": receipt["finish_reason"],
                **receipt,
            }
            self._append(row)
            self.spent += charge
            return {
                **receipt,
                "event": "settle",
                "attempt_key": attempt_key,
                "logical_key": logical_key,
                "cost_cny": str(charge),
                "latency_ms": latency,
            }


def historical_r41(path: Path = HISTORICAL_R41) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    summary = payload.get("summary", {})
    metrics = summary.get("metrics", {}).get("R4.1")
    if not isinstance(metrics, dict):
        raise ValueError("historical P1-05 artifact has no R4.1 metrics")
    return {
        "artifact": str(path),
        "artifact_sha256": _train_sha(path),
        "comparison_type": "historical_unpaired",
        "arm": "R4.1",
        "metrics": metrics,
    }


def output_schema() -> dict[str, Any]:
    return {
        "schema": "wave7.6-7c-bis-run-v1",
        "arms": list(ARMS),
        "files": [
            "manifest.json",
            "contexts.jsonl",
            "attempts.jsonl",
            "usage.jsonl",
            "detail.jsonl",
            "scores.jsonl",
            "pilot_gate.json",
            "summary.json",
        ],
        "variant_config": VARIANT_CONFIG,
        "attempt_fields": [
            "event",
            "attempt_key",
            "logical_key",
            "attempt",
            "cost_cny",
            "input_tokens",
            "output_tokens",
            "latency_ms",
            "finish_reason",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "run"))
    parser.add_argument("--scope", type=Path, default=DEFAULT_SCOPE)
    parser.add_argument("--train", type=Path, default=DEFAULT_TRAIN)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--contexts", type=Path)
    parser.add_argument("--dispatch-live", action="store_true")
    args = parser.parse_args()
    scope, records = load_bis_scope(args.scope, args.train)
    result = {
        "status": "READY_FOR_COST_PILOT",
        "schema": output_schema(),
        "scope_sha256": scope["scope_sha256"],
        "train_sha256": scope["train_sha256"],
        "cases": len(scope["cases"]),
        "arms": list(ARMS),
        "variant_config": VARIANT_CONFIG,
        "pilot_query_ids": scope["pilot_query_ids"],
        "cap_cny": str(CAP_CNY),
        "paid_api_calls": 0,
    }
    if args.command == "preflight":
        print(json.dumps(result, ensure_ascii=False))
        return
    if not args.dispatch_live:
        parser.error("run requires --dispatch-live; no API call is made without it")
    if args.contexts is None:
        parser.error("run requires --contexts containing the four-arm frozen context package")
    env = os.environ
    base, key = env.get("AGENTHUB_RAG_BASE_URL", ""), env.get("AGENTHUB_RAG_API_KEY", "")
    if not key or not _is_verified_aliyun_beijing_openai_endpoint(base):
        raise ValueError("run requires verified Bailian Beijing endpoint and API key")
    contexts = normalize_contexts(scope, _read_jsonl(args.contexts))
    _atomic(
        args.work_dir / "manifest.json",
        {
            **result,
            "status": "RUNNING",
            "paid_api_calls": None,
            "model": MODEL,
            "pricing": PRICING,
            "scope": scope,
        },
    )
    asyncio.run(_run(scope, records, contexts, args.work_dir, base, key))


async def _run(
    scope: dict[str, Any],
    records: dict[str, dict[str, Any]],
    contexts: dict[tuple[str, str], dict[str, Any]],
    work_dir: Path,
    base: str,
    key: str,
) -> None:
    ledger = DurableAttemptLedger(work_dir / "attempts.jsonl")
    pilot = set(scope["pilot_query_ids"])
    scores: list[dict[str, Any]] = []

    def score(case: Mapping[str, Any], arm: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
        content = receipt.get("content", "") if receipt.get("finish_reason") == "stop" else ""
        try:
            decoded = json.loads(content)
        except (TypeError, ValueError):
            decoded = {}
        answer = (
            decoded.get("answer", "")
            if isinstance(decoded, dict) and not decoded.get("unanswerable")
            else ""
        )
        gold = records[case["query_id"]].get("answer", "")
        answers = [gold] if isinstance(gold, str) else []
        answers.extend(records[case["query_id"]].get("answer_aliases", []))
        metrics = (
            formal_run.answer_metrics(answer, answers)
            if receipt.get("event") == "settle"
            else {"exact_match": None, "token_f1": None}
        )
        context = contexts[(case["query_id"], arm)]
        return {
            "query_id": case["query_id"],
            "group_id": case["group_id"],
            "hop": case["hop"],
            "arm": arm,
            "context_sha256": context["messages_sha256"],
            "answer_em": metrics["exact_match"],
            "answer_f1": metrics["token_f1"],
            "finish_reason": receipt.get("finish_reason"),
            "latency_ms": receipt.get("latency_ms"),
            "input_tokens": receipt.get("input_tokens"),
            "output_tokens": receipt.get("output_tokens"),
            "cost_cny": receipt.get("cost_cny"),
            "attempt_key": receipt.get("attempt_key"),
            "valid_output_schema": isinstance(decoded, dict)
            and isinstance(decoded.get("answer"), str)
            and type(decoded.get("unanswerable")) is bool,
        }

    def save_scores() -> None:
        path = work_dir / "scores.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in scores), encoding="utf-8"
        )

    def persist_receipt(case: Mapping[str, Any], arm: str, receipt: Mapping[str, Any]) -> None:
        detail = {
            "query_id": case["query_id"],
            "group_id": case["group_id"],
            "hop": case["hop"],
            "arm": arm,
            "logical_key": receipt.get("logical_key"),
            "attempt_key": receipt.get("attempt_key"),
            "finish_reason": receipt.get("finish_reason"),
            "served_model": receipt.get("served_model"),
            "content": receipt.get("content"),
            "latency_ms": receipt.get("latency_ms"),
            "cost_cny": receipt.get("cost_cny"),
        }
        _append_jsonl(work_dir / "detail.jsonl", detail)
        _append_jsonl(
            work_dir / "usage.jsonl",
            {
                "query_id": case["query_id"],
                "arm": arm,
                "logical_key": receipt.get("logical_key"),
                "attempt_key": receipt.get("attempt_key"),
                "input_tokens": receipt.get("input_tokens"),
                "output_tokens": receipt.get("output_tokens"),
                "cost_cny": receipt.get("cost_cny"),
                "latency_ms": receipt.get("latency_ms"),
                "finish_reason": receipt.get("finish_reason"),
            },
        )

    async with httpx.AsyncClient(
        base_url=base.rstrip("/") + "/",
        headers={"Authorization": "Bearer " + key},
        trust_env=False,
        timeout=120,
        transport=httpx.AsyncHTTPTransport(retries=0),
    ) as client:
        adapter = Bailian1214Adapter(client)
        for qid in scope["pilot_query_ids"]:
            for arm in ARMS:
                receipt = await ledger.call(
                    adapter, f"wave7.6/{qid}/{arm}/answer", contexts[(qid, arm)]["messages"]
                )
                persist_receipt(
                    next(c for c in scope["cases"] if c["query_id"] == qid),
                    arm,
                    receipt,
                )
                scores.append(
                    score(next(c for c in scope["cases"] if c["query_id"] == qid), arm, receipt)
                )
        save_scores()
        gate = {
            "schema": "wave7.6-7c-bis-pilot-gate-v1",
            "pilot_cases": len(pilot),
            "pilot_spend_cny": str(ledger.spent),
            "cap_cny": str(CAP_CNY),
            "status": "PASS" if ledger.spent <= CAP_CNY else "BLOCKED_PILOT_COST_GATE",
        }
        _atomic(work_dir / "pilot_gate.json", gate)
        if gate["status"] != "PASS":
            _atomic(
                work_dir / "summary.json",
                {"status": gate["status"], "historical_R4.1": historical_r41()},
            )
            return
        for case in scope["cases"]:
            if case["query_id"] in pilot:
                continue
            for arm in ARMS:
                receipt = await ledger.call(
                    adapter,
                    f"wave7.6/{case['query_id']}/{arm}/answer",
                    contexts[(case["query_id"], arm)]["messages"],
                )
                persist_receipt(case, arm, receipt)
                scores.append(score(case, arm, receipt))
            save_scores()
    _atomic(
        work_dir / "summary.json",
        {
            "schema": "wave7.6-7c-bis-summary-v1",
            "status": "SUCCEEDED",
            "arms": list(ARMS),
            "cases": len(scope["cases"]),
            "pilot_gate": gate,
            "historical_R4.1": historical_r41(),
            "attempts": len(ledger.events),
            "spend_cny": str(ledger.spent),
            "scope_sha256": scope["scope_sha256"],
            "train_sha256": scope["train_sha256"],
        },
    )


if __name__ == "__main__":
    main()
