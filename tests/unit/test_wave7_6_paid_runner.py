from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e.highhop.frozen_context import sha256
from benchmarks.experiments.e4_rag_e2e.wave7_6_paid_runner import (
    ARMS,
    Bailian1214Adapter,
    DurableAttemptLedger,
    _cost,
    load_bis_scope,
    pilot_case_ids,
    validate_contexts,
)


def _write_scope(tmp_path, count: int = 120):
    ids2 = [f"2hop__{i}" for i in range(count // 2)]
    ids3 = [f"3hop__{i}" for i in range(count - count // 2)]
    train = tmp_path / "train.jsonl"
    train.write_text(
        "".join(
            json.dumps({"id": q, "question": q, "answer": "yes", "paragraphs": []}) + "\n"
            for q in ids2 + ids3
        ),
        encoding="utf-8",
    )
    scope = tmp_path / "scope.json"
    payload = {
        "protocol": "test",
        "status": "FROZEN_OFFLINE_NO_PROVIDER_DISPATCH",
        "source": {"train_sha256": __import__("hashlib").sha256(train.read_bytes()).hexdigest()},
        "cohort": {"query_ids_by_hop": {"2": ids2, "3": ids3}, "query_ids": ids2 + ids3},
    }
    scope.write_text(json.dumps(payload), encoding="utf-8")
    return scope, train, ids2 + ids3


def test_bis_scope_is_exactly_bound_to_train(tmp_path):
    scope_path, train_path, ids = _write_scope(tmp_path)
    scope, records = load_bis_scope(scope_path, train_path)
    assert [c["query_id"] for c in scope["cases"]] == ids
    assert len(records) == 120
    assert len(pilot_case_ids(scope["cases"])) == 10


def test_context_validation_requires_same_four_arm_scope(tmp_path):
    scope_path, train_path, _ = _write_scope(tmp_path)
    scope, _ = load_bis_scope(scope_path, train_path)
    rows = []
    for case in scope["cases"]:
        for arm in ARMS:
            passages = [{"chunk_id": "c1", "body": "evidence"}]
            messages = [
                {"role": "system", "content": "json"},
                {"role": "user", "content": "evidence"},
            ]
            rows.append(
                {
                    "query_id": case["query_id"],
                    "hop": case["hop"],
                    "group_id": case["group_id"],
                    "arm": arm,
                    "messages": messages,
                    "ordered_passages": passages,
                    "messages_sha256": sha256(messages),
                    "ordered_passages_sha256": sha256(passages),
                }
            )
    validated = validate_contexts(scope, rows)
    assert len(validated) == len(scope["cases"]) * 4
    with pytest.raises(ValueError, match="all four arms"):
        validate_contexts(scope, rows[:-1])


@pytest.mark.asyncio
async def test_bailian_adapter_normalizes_usage_and_finish_reason():
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "deepseek-v4.1-flash-1214"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [
                    {
                        "message": {"content": '{"answer":"yes","unanswerable":false}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    async with httpx.AsyncClient(
        base_url="https://example.invalid/", transport=httpx.MockTransport(handler)
    ) as client:
        receipt = await Bailian1214Adapter(client).complete([{"role": "user", "content": "x"}])
    assert receipt["input_tokens"] == 11
    assert receipt["output_tokens"] == 3
    assert receipt["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_attempt_ledger_persists_reserve_and_settle(tmp_path):
    class FakeAdapter:
        async def complete(self, messages, *, max_tokens):
            return {
                "content": "{}",
                "finish_reason": "length",
                "input_tokens": 10,
                "output_tokens": 2,
                "served_model": "deepseek-v4.1-flash-1214",
            }

    path = tmp_path / "attempts.jsonl"
    ledger = DurableAttemptLedger(path, cap=Decimal("1"))
    receipt = await ledger.call(FakeAdapter(), "logical", [{"role": "user", "content": "x"}])
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["event"] for event in events] == ["reserve", "settle"]
    assert receipt["finish_reason"] == "length"
    assert receipt["latency_ms"] >= 0
    assert ledger.spent == _cost(10, 2)
