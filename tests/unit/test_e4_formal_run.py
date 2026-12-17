"""E4 route, paid receipt and resume regressions with a fake provider."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e.formal_run import Meter, _selection
from benchmarks.experiments.e4_rag_e2e.protocol import GENERATION_CONFIG


@pytest.mark.asyncio
async def test_provider_receipt_is_counted_once_and_survives_resume(tmp_path):
    def transport(request):
        assert json.loads(request.content)["max_tokens"] == 1024
        return httpx.Response(
            200,
            json={
                "model": GENERATION_CONFIG["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    path = tmp_path / "ledger.jsonl"
    async with httpx.AsyncClient(
        base_url="https://test.invalid/", transport=httpx.MockTransport(transport)
    ) as client:
        with path.open("w", encoding="utf-8") as stream:
            first = await Meter(stream, []).call(client, "same", [], GENERATION_CONFIG)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        with path.open("a", encoding="utf-8") as stream:
            resumed = Meter(stream, rows)
            assert await resumed.call(client, "same", [], GENERATION_CONFIG) == first
            assert resumed.spent == Decimal("0.00006")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_unknown_provider_charge_prevents_a_resume(tmp_path):
    with (tmp_path / "ledger.jsonl").open("w", encoding="utf-8") as stream:
        with pytest.raises(RuntimeError, match="reconcil|Resolve"):
            Meter(stream, [{"event": "reserve", "key": "unknown", "amount": "0.005"}])


@pytest.mark.asyncio
async def test_provider_400_is_charged_at_bound_without_replay(tmp_path):
    attempts = []

    def reject(request):
        attempts.append(request)
        return httpx.Response(400)

    path = tmp_path / "ledger.jsonl"
    async with httpx.AsyncClient(
        base_url="https://test.invalid/", transport=httpx.MockTransport(reject)
    ) as client:
        with path.open("w", encoding="utf-8") as stream:
            first = await Meter(stream, []).call(client, "reject", [], GENERATION_CONFIG)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        with path.open("a", encoding="utf-8") as stream:
            resumed = Meter(stream, rows)
            assert await resumed.call(client, "reject", [], GENERATION_CONFIG) == first
            assert resumed.spent == resumed.locked == Decimal(rows[0]["amount"])

    assert len(attempts) == 1
    assert first["status"] == "HTTP_400_USAGE_UNCONFIRMED"


def test_selector_uses_only_valid_nonduplicate_candidate_ids():
    ranked = [{"chunk_id": str(i)} for i in range(15)]
    assert _selection('{"ids":[4,1]}', ranked) == ([ranked[4], ranked[1]], True)
    assert _selection('{"ids":[4,4]}', ranked) == (ranked[:5], False)
    assert _selection('{"ids":[14]}', ranked) == (ranked[:5], False)
