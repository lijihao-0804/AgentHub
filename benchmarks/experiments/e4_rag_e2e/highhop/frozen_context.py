"""Private, hash-bound context packages for Wave 6 generation comparisons."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

SCHEMA = "agenthub-highhop-frozen-context-v1"
ARMS = ("R1", "R3", "R5", "R6a", "R6b")
ANSWER_VARIANTS = ("R6b_base", "R6b_cot", "R6b_think")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _passages(rows: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    passages = []
    for row in rows:
        chunk_id = row.get("chunk_id")
        body = row.get("body")
        if not isinstance(chunk_id, str) or not chunk_id or not isinstance(body, str):
            raise ValueError("each passage requires a non-empty chunk_id and exact body text")
        passages.append({"chunk_id": chunk_id, "body": body})
    if not passages or len({p["chunk_id"] for p in passages}) != len(passages):
        raise ValueError("passages must be non-empty and have unique ordered IDs")
    return passages


def render_messages(
    question: str, passages: list[dict[str, str]], instruction: str
) -> list[dict[str, str]]:
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question is required")
    context = [{"chunk_id": p["chunk_id"], "body": p["body"]} for p in passages]
    return [
        {"role": "system", "content": instruction},
        {
            "role": "user",
            "content": json.dumps(
                {"question": question, "passages": context},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]


def make_package(
    records: list[dict[str, Any]],
    *,
    source_scope_sha256: str,
    model: str,
    variants: dict[str, dict[str, Any]],
    pilot_query_ids: list[str],
) -> dict[str, Any]:
    """Package per-arm ordered passage text and exact per-variant messages.

    Input rows have query_id, hop, support_group, question, answers and arms mapping
    each of the five E4 arms to ordered passages. R6b gets three prompt variants.
    """
    if len(source_scope_sha256) != 64:
        raise ValueError("source scope SHA-256 is required")
    if tuple(variants) != ANSWER_VARIANTS:
        raise ValueError(f"variants must be ordered as {ANSWER_VARIANTS}")
    packaged = []
    seen = set()
    for row in records:
        qid = row.get("query_id")
        if not isinstance(qid, str) or not qid or qid in seen:
            raise ValueError("query_id values must be non-empty and unique")
        seen.add(qid)
        arms = row.get("arms")
        if not isinstance(arms, dict) or set(arms) != set(ARMS):
            raise ValueError(f"{qid} must provide the same five-arm pool: {ARMS}")
        arm_data = {}
        for arm in ARMS:
            passages = _passages(arms[arm])
            arm_data[arm] = {
                "ordered_passages": passages,
                "ordered_passage_ids": [p["chunk_id"] for p in passages],
                "body_sha256": [sha256(p["body"]) for p in passages],
                "context_sha256": sha256(passages),
            }
        context = arm_data["R6b"]["ordered_passages"]
        r6b_variants = {}
        for name in ANSWER_VARIANTS:
            cfg = variants[name]
            messages = render_messages(row["question"], context, cfg["instruction"])
            r6b_variants[name] = {
                "model": model,
                "temperature": 0,
                "enable_thinking": bool(cfg["enable_thinking"]),
                "max_tokens": int(cfg["max_tokens"]),
                "messages": messages,
                "messages_sha256": sha256(messages),
                "r6b_context_sha256": arm_data["R6b"]["context_sha256"],
            }
        packaged.append(
            {
                "query_id": qid,
                "hop": int(row["hop"]),
                "support_group": row["support_group"],
                "question": row["question"],
                "answers": row["answers"],
                "arms": arm_data,
                "r6b_variants": r6b_variants,
            }
        )
    if len(pilot_query_ids) != 10 or len(set(pilot_query_ids)) != 10:
        raise ValueError("the frozen pilot must contain 10 unique query IDs")
    if not set(pilot_query_ids) <= seen:
        raise ValueError("pilot IDs must belong to the frozen question scope")
    return {
        "schema": SCHEMA,
        "source_scope_sha256": source_scope_sha256,
        "arms": list(ARMS),
        "answer_variants": list(ANSWER_VARIANTS),
        "pilot_query_ids": pilot_query_ids,
        "records": packaged,
    }


def validate_package(package: dict[str, Any]) -> None:
    if package.get("schema") != SCHEMA or package.get("arms") != list(ARMS):
        raise ValueError("unsupported or incomplete frozen-context package")
    if package.get("answer_variants") != list(ANSWER_VARIANTS):
        raise ValueError("answer variant set/order mismatch")
    pilots = package.get("pilot_query_ids", [])
    if len(pilots) != 10 or len(set(pilots)) != 10:
        raise ValueError("frozen package must bind exactly 10 pilot query IDs")
    record_ids = [row.get("query_id") for row in package.get("records", [])]
    if not set(pilots) <= set(record_ids):
        raise ValueError("pilot IDs do not belong to the frozen package")
    for row in package.get("records", []):
        r6b = row["arms"]["R6b"]
        if r6b["ordered_passage_ids"] != [p["chunk_id"] for p in r6b["ordered_passages"]]:
            raise ValueError("R6b passage IDs/order binding failed")
        if r6b["body_sha256"] != [sha256(p["body"]) for p in r6b["ordered_passages"]]:
            raise ValueError("R6b body hash verification failed")
        expected = r6b["context_sha256"]
        if expected != sha256(r6b["ordered_passages"]):
            raise ValueError("R6b context hash verification failed")
        for variant in ANSWER_VARIANTS:
            item = row["r6b_variants"][variant]
            if item["r6b_context_sha256"] != expected:
                raise ValueError("answer variants are not bound to the same R6b context")
            messages = item["messages"]
            if item["messages_sha256"] != sha256(messages):
                raise ValueError("exact prompt message hash verification failed")
            user = json.loads(messages[1]["content"])
            if user.get("passages") != r6b["ordered_passages"]:
                raise ValueError("rendered prompt passage order/body differs from R6b")
