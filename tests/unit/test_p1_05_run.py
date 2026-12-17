"""Offline tests for the P1-05 live formal runner and its aggregation."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e.p1_05_router import FEATURE_NAMES
from benchmarks.experiments.e4_rag_e2e.p1_05_run import (
    ARMS,
    RETRY_DELAYS,
    P1Meter,
    _canonical_sha256,
    _git_build_sha,
    _pilot_projection,
    _sha256_file,
    _validated_configs,
    aggregate_rows,
    build_pareto,
    load_candidate_artifact,
    load_prepared_run,
    load_route_artifact,
    preflight_summary,
    render_pareto_svg,
    run_formal,
    run_pilot,
)
from benchmarks.experiments.e4_rag_e2e.protocol import GENERATION_CONFIG


def _records(prefix: str, count: int) -> list[dict]:
    records = []
    for index in range(count):
        query_id = f"2hop__{prefix}_{index:04d}"
        paragraphs = [
            {
                "idx": paragraph,
                "title": f"{prefix}-{index}-{paragraph}",
                "paragraph_text": (
                    f"{prefix} case {index} paragraph {paragraph} fact {index * 100 + paragraph}."
                ),
                "is_supporting": paragraph in (0, 1),
            }
            for paragraph in range(12)
        ]
        records.append(
            {
                "id": query_id,
                "question": f"Question {prefix} {index}?",
                "answer": "answer",
                "answer_aliases": [],
                "answerable": True,
                "paragraphs": paragraphs,
                "question_decomposition": [
                    {"id": f"{query_id}__1", "question": "first sub-question"},
                    {"id": f"{query_id}__2", "question": "second sub-question"},
                ],
            }
        )
    return records


def _write_dataset(path: Path, prefix: str, count: int) -> list[dict]:
    records = _records(prefix, count)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return records


def _candidates(records: list[dict], *, group_size: int = 2) -> list[dict]:
    candidates = []
    for index, record in enumerate(records):
        query_id = record["id"]
        ranking = [
            {
                "chunk_id": f"{query_id}::paragraph::{paragraph}:0",
                "document_id": f"{query_id}::paragraph::{paragraph}",
                "rerank_score": float(12 - paragraph),
            }
            for paragraph in range(12)
        ]
        candidates.append(
            {
                "query_id": query_id,
                "case_id": query_id,
                "group_id": f"group-{index // group_size}",
                "arms": {"qwen3_rerank": {"rerank_ranking": ranking}},
            }
        )
    return candidates


def _write_artifact(
    tmp_path: Path,
    *,
    name: str = "confirmation",
    dataset_prefix: str = "conf",
    count: int = 12,
) -> tuple[Path, Path, Path, list[dict], str]:
    raw_path = tmp_path / "musique_ans_v1.0_dev.jsonl"
    records = _write_dataset(raw_path, dataset_prefix, count)
    candidates = _candidates(records)
    artifact_path = tmp_path / f"{name}_rankings.json"
    candidate_sha = _canonical_sha256(candidates)
    protocol = f"test-protocol-{name}"
    artifact_path.write_text(
        json.dumps(
            {
                "status": "TEST_RANKINGS_FROZEN",
                "protocol": protocol,
                "created_at_utc": "2026-12-18T00:00:00+00:00",
                "source_sha256": _sha256_file(raw_path),
                "r0_selection": "bge_dense_only",
                "r1_selection": "qwen3_rerank",
                "candidate_sha256": candidate_sha,
                "candidate_count": len(candidates),
                "candidates": candidates,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return artifact_path, raw_path, tmp_path, candidates, candidate_sha


def _write_routes(
    path: Path,
    candidates: list[dict],
    *,
    candidate_sha: str | None = None,
    r41=None,
    r42=None,
    protocol: str | None = None,
) -> Path:
    r41 = r41 or (lambda index: index % 2 == 0)
    r42 = r42 or (lambda index: index % 3 == 0)
    payload = {
        "schema": "p1-05-frozen-route-decisions-v1",
        "arms": {
            "R4.1": [
                {
                    "query_id": candidate["query_id"],
                    "decision": 1 if r41(index) else 0,
                }
                for index, candidate in enumerate(candidates)
            ],
            "R4.2": [
                {
                    "query_id": candidate["query_id"],
                    "decision": bool(r42(index)),
                }
                for index, candidate in enumerate(candidates)
            ],
        },
    }
    if candidate_sha is not None:
        payload["candidate_sha256"] = candidate_sha
    if protocol is not None:
        payload["protocol"] = protocol
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _is_selector(body: dict) -> bool:
    messages = body.get("messages", [])
    system = next(
        (message.get("content", "") for message in messages if message.get("role") == "system"),
        "",
    )
    return "Select up to five complementary passages" in system


def _mock_provider(answer_text: str = "answer"):
    requests: list[tuple[bool, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        selector = _is_selector(body)
        requests.append((selector, body))
        if selector:
            content = json.dumps({"ids": [0, 1, 2, 3, 4]})
            prompt_tokens, completion_tokens = 80, 10
        else:
            content = json.dumps({"answer": answer_text, "unanswerable": False})
            prompt_tokens, completion_tokens = 100, 20
        return httpx.Response(
            200,
            json={
                "model": GENERATION_CONFIG["model"],
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": content},
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            },
        )

    return handler, requests


def test_model_configuration_is_exact_and_shared() -> None:
    generation, selector = _validated_configs()
    assert generation == selector
    assert generation == {
        "model": "deepseek-v4.1-flash-1214",
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": 1024,
    }


def test_route_loader_validates_exact_coverage_and_formats(tmp_path) -> None:
    artifact_path, _, _, candidates, candidate_sha = _write_artifact(tmp_path)
    candidates = candidates[:6]
    ids = [candidate["query_id"] for candidate in candidates]
    artifact = load_candidate_artifact(artifact_path)
    assert artifact.scope == "test-protocol-confirmation"

    canonical = _write_routes(
        tmp_path / "routes.json",
        candidates,
        candidate_sha=candidate_sha,
        r41=lambda index: index % 2 == 0,
        r42=lambda index: index == 0,
    )
    parsed = load_route_artifact(
        canonical,
        expected_query_ids=ids,
        candidate_sha256=candidate_sha,
        expected_scope=artifact.scope,
    )
    assert parsed.decisions["R4.1"] == {
        query_id: index % 2 == 0 for index, query_id in enumerate(ids)
    }
    assert parsed.decisions["R4.2"][ids[0]] is True
    assert sum(parsed.decisions["R4.2"].values()) == 1

    row_style = tmp_path / "row_routes.json"
    row_style.write_text(
        json.dumps(
            {
                "candidate_sha256": candidate_sha,
                "decisions": [
                    {
                        "query_id": query_id,
                        "R4.1": index % 2 == 0,
                        "R4.2": index % 2 == 1,
                    }
                    for index, query_id in enumerate(ids)
                ],
            }
        ),
        encoding="utf-8",
    )
    mapped = load_route_artifact(
        row_style, expected_query_ids=ids, candidate_sha256=candidate_sha
    )
    assert mapped.decisions["R4.2"][ids[1]] is True
    assert mapped.decisions["R4.1"][ids[1]] is False

    with pytest.raises(ValueError, match="cover exactly"):
        _write_routes(
            tmp_path / "missing.json",
            candidates[:-1],
            candidate_sha=candidate_sha,
        )
        load_route_artifact(
            tmp_path / "missing.json",
            expected_query_ids=ids,
            candidate_sha256=candidate_sha,
        )

    invalid = json.loads(canonical.read_text(encoding="utf-8"))
    invalid["arms"]["R4.1"][0]["decision"] = 2
    bad_path = tmp_path / "bad_decision.json"
    bad_path.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(ValueError, match="boolean or 0/1"):
        load_route_artifact(
            bad_path, expected_query_ids=ids, candidate_sha256=candidate_sha
        )


def test_candidate_artifact_rejects_tampering_and_missing_groups(tmp_path) -> None:
    artifact_path, _, _, _, _ = _write_artifact(tmp_path)
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    data["candidate_sha256"] = "0" * 64
    artifact_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="candidate_sha256"):
        load_candidate_artifact(artifact_path)

    artifact_path, _, _, _, _ = _write_artifact(tmp_path, name="missing-group")
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    data["candidates"][0].pop("group_id")
    data["candidate_sha256"] = _canonical_sha256(data["candidates"])
    artifact_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="group_id"):
        load_candidate_artifact(artifact_path)


def test_candidate_provenance_binds_bytes_and_allows_distinct_protocols(tmp_path) -> None:
    artifact_path, _, _, _, _ = _write_artifact(tmp_path)
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    provenance_path = tmp_path / "rerank_provenance.json"
    provenance = {
        "status": "TEST_RERANK_PROVENANCE_FROZEN",
        "protocol": "test-rerank-provenance-v1",
        "candidate_sha256": data["candidate_sha256"],
        "source_sha256": data["source_sha256"],
        "r0_selection": data["r0_selection"],
        "r1_selection": data["r1_selection"],
        "raw_rankings_file_sha256": _sha256_file(artifact_path),
    }
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")

    artifact = load_candidate_artifact(artifact_path, provenance_path=provenance_path)
    assert artifact.metadata["protocol"] == data["protocol"]
    assert artifact.metadata["raw_rankings_file_sha256"] == _sha256_file(artifact_path)

    provenance["raw_rankings_file_sha256"] = "0" * 64
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")
    with pytest.raises(ValueError, match="raw_rankings_file_sha256"):
        load_candidate_artifact(artifact_path, provenance_path=provenance_path)

    provenance["raw_rankings_file_sha256"] = _sha256_file(artifact_path)
    provenance["source_sha256"] = "1" * 64
    provenance_path.write_text(json.dumps(provenance), encoding="utf-8")
    with pytest.raises(ValueError, match="source_sha256"):
        load_candidate_artifact(artifact_path, provenance_path=provenance_path)


def test_pilot_projection_counts_prefix_once_and_disjoint_twice() -> None:
    prefix = _pilot_projection(
        pilot_cost=Decimal("0.40"),
        pilot_cases=10,
        confirmation_cases=100,
        mode="confirmation_prefix",
        max_cny=Decimal("15"),
    )
    assert Decimal(prefix["projected_total_cost_cny"]) == Decimal("4.0")
    assert prefix["within_budget"] is True
    assert prefix["pilot_counted_once_in_confirmation"] is True

    disjoint = _pilot_projection(
        pilot_cost=Decimal("0.40"),
        pilot_cases=10,
        confirmation_cases=100,
        mode="disjoint",
        max_cny=Decimal("15"),
    )
    assert Decimal(disjoint["projected_total_cost_cny"]) == Decimal("4.40")
    assert disjoint["pilot_counted_once_in_confirmation"] is False

    over = _pilot_projection(
        pilot_cost=Decimal("2.0"),
        pilot_cases=10,
        confirmation_cases=100,
        mode="confirmation_prefix",
        max_cny=Decimal("15"),
    )
    assert Decimal(over["projected_total_cost_cny"]) == Decimal("20.0")
    assert over["within_budget"] is False


def test_manifest_binds_git_build_sha_and_is_stable(tmp_path) -> None:
    artifact_path, raw_path, _, candidates, candidate_sha = _write_artifact(
        tmp_path, count=12
    )
    routes_path = _write_routes(
        tmp_path / "routes.json",
        candidates,
        candidate_sha=candidate_sha,
    )
    output_dir = tmp_path / "run"
    prepared = load_prepared_run(
        candidates_path=artifact_path,
        routes_path=routes_path,
        raw_data_path=raw_path,
        output_dir=output_dir,
    )
    build_sha = _git_build_sha()
    assert prepared.build_sha == build_sha
    assert prepared.manifest["build_sha"] == build_sha
    assert prepared.manifest["concurrency"] == 4
    assert prepared.manifest["timeout_seconds"] == 90.0
    assert prepared.manifest["timeout_seconds"] == prepared.timeout_seconds

    resumed = load_prepared_run(
        candidates_path=artifact_path,
        routes_path=routes_path,
        raw_data_path=raw_path,
        output_dir=output_dir,
    )
    assert resumed.manifest == prepared.manifest
    preflight = preflight_summary(prepared)
    assert preflight["build_sha"] == build_sha
    assert preflight["spend_policy"]["concurrency"] == 4
    assert preflight["spend_policy"]["timeout_seconds"] == 90.0
    assert preflight["paid_api_calls"] == 0
    assert not (output_dir / "manifest.json").exists()


@pytest.mark.asyncio
async def test_retrying_meter_reserves_before_every_attempt_and_reuses_settlement(
    tmp_path,
) -> None:
    statuses = [429, 503, 500, 200]
    calls = 0
    ledger_path = tmp_path / "ledger.jsonl"
    observed_reserve_counts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        lines = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        reserve_count = sum(row["event"] == "reserve" for row in lines)
        observed_reserve_counts.append(reserve_count)
        assert lines[-1]["event"] == "reserve"
        status = statuses[calls - 1]
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(
            200,
            json={
                "model": GENERATION_CONFIG["model"],
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"ok":true}'}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await asyncio.sleep(0)

    messages = [{"role": "user", "content": "hello"}]
    config = {"model": GENERATION_CONFIG["model"], "max_tokens": 1024}
    bound = Decimal(len(json.dumps(messages, ensure_ascii=True).encode()) + 2048) * 2 / 1_000_000
    bound += Decimal(1024 * 8) / 1_000_000

    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        with ledger_path.open("w", encoding="utf-8") as stream:
            meter = P1Meter(
                stream,
                [],
                ceiling=Decimal("10"),
                retry_delays=RETRY_DELAYS,
                sleep=fake_sleep,
            )
            receipt = await meter.call(client, "case/selector", messages, config)
        events = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with ledger_path.open("a", encoding="utf-8") as stream:
            resumed = P1Meter(
                stream,
                events,
                ceiling=Decimal("10"),
                retry_delays=RETRY_DELAYS,
                sleep=fake_sleep,
            )
            cached = await resumed.call(client, "case/selector", messages, config)

    assert calls == 4
    assert observed_reserve_counts == [1, 2, 3, 4]
    assert delays == list(RETRY_DELAYS)
    assert receipt["event"] == "settle"
    assert receipt["attempt_count"] == 4
    assert cached == receipt
    assert [row["event"] for row in events] == [
        "reserve",
        "locked_no_retry",
        "reserve",
        "locked_no_retry",
        "reserve",
        "locked_no_retry",
        "reserve",
        "settle",
    ]
    assert Decimal(receipt["total_charge_cny"]) == 3 * bound + Decimal("0.00006")
    assert meter.spent == Decimal(receipt["total_charge_cny"])
    assert resumed.spent == meter.spent


@pytest.mark.asyncio
async def test_retry_exhaustion_locks_each_attempt_and_allows_next_case(tmp_path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 4:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "model": GENERATION_CONFIG["model"],
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"ok":true}'}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    async def fake_sleep(delay: float) -> None:
        await asyncio.sleep(0)

    ledger_path = tmp_path / "ledger.jsonl"
    messages = [{"role": "user", "content": "hello"}]
    config = {"model": GENERATION_CONFIG["model"], "max_tokens": 1024}
    bound = Decimal(len(json.dumps(messages, ensure_ascii=True).encode()) + 2048) * 2 / 1_000_000
    bound += Decimal(1024 * 8) / 1_000_000
    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        with ledger_path.open("w", encoding="utf-8") as stream:
            meter = P1Meter(
                stream,
                [],
                ceiling=Decimal("10"),
                retry_delays=RETRY_DELAYS,
                sleep=fake_sleep,
            )
            failed = await meter.call(client, "case0/answer", messages, config)
            cached = await meter.call(client, "case0/answer", messages, config)
            succeeded = await meter.call(client, "case0/selector", messages, config)

    assert failed["event"] == "locked_no_retry"
    assert failed["status"] == "ERROR_UNKNOWN_HTTP_503"
    assert failed["attempt_count"] == 4
    assert Decimal(failed["total_charge_cny"]) == 4 * bound
    assert cached == failed
    assert succeeded["event"] == "settle"
    assert calls == 5


@pytest.mark.asyncio
async def test_http_400_is_locked_once_without_retry_and_cached(tmp_path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="rejected")

    messages = [{"role": "user", "content": "hello"}]
    config = {"model": GENERATION_CONFIG["model"], "max_tokens": 1024}
    bound = Decimal(
        len(json.dumps(messages, ensure_ascii=True).encode()) + 2048
    ) * 2 / 1_000_000
    bound += Decimal(1024 * 8) / 1_000_000
    ledger_path = tmp_path / "ledger.jsonl"
    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        with ledger_path.open("w", encoding="utf-8") as stream:
            meter = P1Meter(stream, [], ceiling=Decimal("10"))
            failed = await meter.call(client, "case/selector", messages, config)
            cached = await meter.call(client, "case/selector", messages, config)

    assert calls == 1
    assert failed["status"] == "HTTP_400_USAGE_UNCONFIRMED"
    assert failed["attempt_count"] == 1
    assert Decimal(failed["total_charge_cny"]) == bound
    assert cached == failed
    assert meter.spent == meter.locked == bound


def test_unresolved_reserved_attempt_blocks_resume(tmp_path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text(
        json.dumps(
            {
                "event": "reserve",
                "key": "case/answer#attempt=0",
                "logical_key": "case/answer",
                "attempt": 0,
                "amount": "1.0",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
    ]
    with ledger_path.open("a", encoding="utf-8") as stream:
        with pytest.raises(RuntimeError, match="Resolve the earlier"):
            P1Meter(stream, events, ceiling=Decimal("10"))


@pytest.mark.asyncio
async def test_budget_is_checked_before_retrying(tmp_path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    async def fake_sleep(delay: float) -> None:
        await asyncio.sleep(0)

    messages = [{"role": "user", "content": "hello"}]
    config = {"model": GENERATION_CONFIG["model"], "max_tokens": 1024}
    bound = Decimal(len(json.dumps(messages, ensure_ascii=True).encode()) + 2048) * 2 / 1_000_000
    bound += Decimal(1024 * 8) / 1_000_000

    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        with (tmp_path / "ledger.jsonl").open("w", encoding="utf-8") as stream:
            meter = P1Meter(
                stream,
                [],
                ceiling=bound * Decimal("1.5"),
                retry_delays=RETRY_DELAYS,
                sleep=fake_sleep,
            )
            with pytest.raises(RuntimeError, match="insufficient unspent budget"):
                await meter.call(client, "case/answer", messages, config)
    assert calls == 1
    rows = [
        json.loads(line)
        for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["event"] for row in rows] == ["reserve", "locked_no_retry"]


@pytest.mark.asyncio
async def test_prefix_pilot_and_formal_reuse_ten_cases_without_double_billing(
    tmp_path,
) -> None:
    artifact_path, raw_path, _, candidates, candidate_sha = _write_artifact(
        tmp_path, count=12
    )
    routes_path = _write_routes(
        tmp_path / "routes.json",
        candidates,
        candidate_sha=candidate_sha,
    )
    output_dir = tmp_path / "run"
    handler, requests = _mock_provider()

    prepared = load_prepared_run(
        candidates_path=artifact_path,
        routes_path=routes_path,
        raw_data_path=raw_path,
        output_dir=output_dir,
        concurrency=1,
    )
    before = preflight_summary(prepared)
    assert before["manifest_state"] == "not_yet_written"
    assert before["paid_api_calls"] == 0
    assert before["pilot"]["cases"] == 10
    assert before["pilot"]["mode"] == "confirmation_prefix"
    assert before["confirmation_planned_calls"] == {
        "cases": 12,
        "answer_calls": 48,
        "selector_calls": 22,
        "total_calls": 70,
    }
    assert before["pilot"]["planned_calls"]["total_calls"] == 59
    assert before["post_pilot_planned_calls"] == 11
    assert not (output_dir / "manifest.json").exists()

    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        pilot = await run_pilot(prepared, client)
        assert len(requests) == 59
        assert pilot["within_budget"] is True
        assert pilot["cases"] == 10
        assert pilot["paid_api_calls"] == 59
        assert pilot["pilot_counted_once_in_confirmation"] is True
        assert pilot["build_sha"] == _git_build_sha()
        assert pilot["concurrency"] == 1
        assert pilot["ledger_after_pilot"]["pending_reserve_events"] == 0
        pilot_partial = [
            json.loads(line)
            for line in (output_dir / "pilot_partial_scores.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert len(pilot_partial) == 40

        summary = await run_formal(prepared, client)

    assert len(requests) == 70
    assert summary["status"] == "SUCCEEDED"
    assert summary["build_sha"] == _git_build_sha()
    assert summary["concurrency"] == 1
    assert summary["timeout_seconds"] == 90.0
    assert summary["cases"] == 12
    assert summary["cost"]["total_occupied_cny"] == "0.02256"
    assert summary["cost"]["pilot_cost_cny"] == "0.01896"
    assert summary["cost"]["confirmation_rows_cost_cny"] == "0.02256"
    assert summary["cost"]["pilot_counted_once_in_confirmation"] is True
    assert summary["cost"]["reconciliation_matches"] is True
    assert summary["cost"]["known_prompt_tokens"] == 12 * 400 + 22 * 80
    assert summary["cost"]["known_completion_tokens"] == 12 * 80 + 22 * 10
    assert summary["cost"]["usage_complete_rows"] == 48
    assert summary["metrics"]["R1"]["answer_f1"] == 1.0
    assert summary["metrics"]["R1"]["answer_prompt_tokens"] == 1200
    assert summary["metrics"]["R3"]["selector_prompt_tokens"] == 960
    assert summary["metrics"]["R4.1"]["selector_prompt_tokens"] == 480
    assert summary["metrics"]["R4.2"]["selector_prompt_tokens"] == 320
    assert summary["paired_comparisons"]["R4.2 - R1"]["ties"] == 12
    assert summary["paired_comparisons"]["R4.2 - R3"]["ties"] == 12
    assert summary["paired_comparisons"]["R3 - R1"]["ties"] == 12
    for comparison in ("R4.2 - R1", "R4.2 - R3", "R3 - R1"):
        row = summary["paired_comparisons"][comparison]
        assert row["grouped_bootstrap_ci_95"] == [0.0, 0.0]
        assert row["source_groups"] == 6

    scores = [
        json.loads(line)
        for line in (output_dir / "scores.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(scores) == 48
    assert all(set(row["features"]) == set(FEATURE_NAMES) for row in scores)
    for query_id in {row["query_id"] for row in scores}:
        arm_rows = [row for row in scores if row["query_id"] == query_id]
        assert len(arm_rows) == 4
        assert all(row["features"] == arm_rows[0]["features"] for row in arm_rows)
    assert len(
        [
            json.loads(line)
            for line in (output_dir / "pilot_scores.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
    ) == 40
    assert len(
        [
            json.loads(line)
            for line in (output_dir / "confirmation_partial_scores.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
    ) == 48
    progress = json.loads((output_dir / "progress.json").read_text(encoding="utf-8"))
    assert progress["phase"] == "confirmation"
    assert progress["build_sha"] == _git_build_sha()
    assert progress["completed_cases"] == 12
    assert progress["planned_cases"] == 12
    assert len(
        [
            json.loads(line)
            for line in (output_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        ]
    ) == 140

    pareto = json.loads((output_dir / "pareto.json").read_text(encoding="utf-8"))
    assert [point["arm"] for point in pareto["frontier"]] == ["R1"]
    assert {point["arm"]: point["pareto_optimal"] for point in pareto["points"]} == {
        "R1": True,
        "R4.1": False,
        "R4.2": False,
        "R3": False,
    }
    svg = ET.fromstring((output_dir / "pareto.svg").read_text(encoding="utf-8"))
    assert svg.tag.endswith("svg")
    svg_text = (output_dir / "pareto.svg").read_text(encoding="utf-8")
    for arm in ARMS:
        assert arm in svg_text
    assert "NaN" not in svg_text and "inf" not in svg_text.lower()

    for _selector, body in requests:
        assert body["model"] == "deepseek-v4.1-flash-1214"
        assert body["temperature"] == 0
        assert body["enable_thinking"] is False
        assert body["max_tokens"] == 1024

    marker = "conf case 0 paragraph 0"
    case0_selectors = [
        body
        for selector, body in requests
        if selector and marker in json.dumps(body, ensure_ascii=False)
    ]
    case0_answers = [
        body
        for selector, body in requests
        if not selector and marker in json.dumps(body, ensure_ascii=False)
    ]
    assert len(case0_selectors) == 3
    assert len(case0_answers) == 4
    assert all(body["messages"] == case0_selectors[0]["messages"] for body in case0_selectors)
    assert all(body["messages"] == case0_answers[0]["messages"] for body in case0_answers)

    analyzed = aggregate_rows(scores)
    assert analyzed["metrics"]["R1"]["cases"] == 12

    rerun = await run_formal(
        prepared,
        httpx.AsyncClient(
            base_url="https://test.invalid/",
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        ),
    )
    assert rerun["status"] == "SUCCEEDED"
    assert len(requests) == 70


@pytest.mark.asyncio
async def test_formal_refuses_when_pilot_projection_exceeded(tmp_path) -> None:
    artifact_path, raw_path, _, candidates, candidate_sha = _write_artifact(
        tmp_path, count=12
    )
    routes_path = _write_routes(
        tmp_path / "routes.json",
        candidates,
        candidate_sha=candidate_sha,
    )
    output_dir = tmp_path / "run"
    handler, requests = _mock_provider()
    prepared = load_prepared_run(
        candidates_path=artifact_path,
        routes_path=routes_path,
        raw_data_path=raw_path,
        output_dir=output_dir,
        concurrency=1,
    )
    async with httpx.AsyncClient(
        base_url="https://test.invalid/",
        transport=httpx.MockTransport(handler),
    ) as client:
        pilot = await run_pilot(prepared, client)
        assert len(requests) == 59
        pilot["within_budget"] = False
        pilot["status"] = "PROJECTED_OVER_BUDGET"
        (output_dir / "pilot.json").write_text(json.dumps(pilot), encoding="utf-8")
        with pytest.raises(RuntimeError, match="pilot projected cost exceeds"):
            await run_formal(prepared, client)
    assert len(requests) == 59


def _synthetic_rows() -> list[dict]:
    rows = []
    f1 = {
        "R1": [0.2, 0.4, 0.4, 0.2, 0.6, 0.4, 0.2, 0.6],
        "R4.1": [0.4, 0.4, 0.4, 0.4, 0.4, 0.4, 0.4, 0.4],
        "R4.2": [0.6, 0.4, 0.2, 0.6, 0.8, 0.4, 0.4, 0.6],
        "R3": [0.6, 0.6, 0.6, 0.6, 0.6, 0.6, 0.6, 0.6],
    }
    for index in range(8):
        for arm_index, arm in enumerate(ARMS):
            score = f1[arm][index]
            rows.append(
                {
                    "arm": arm,
                    "query_id": f"q{index}",
                    "group_id": f"g{index // 2}",
                    "extra_llm": arm in {"R3", "R4.1"},
                    "selector_valid": True if arm in {"R3", "R4.1"} else None,
                    "status": "OK",
                    "valid_json": True,
                    "answer_em": score / 2,
                    "answer_f1": score,
                    "visible_evidence_recall": 0.5 + arm_index / 20,
                    "complete_evidence_coverage": 0.25,
                    "latency_ms": 100.0 + arm_index * 20,
                    "cost_cny": str(Decimal("0.001") + Decimal(arm_index) * Decimal("0.0005")),
                    "answer_status": "OK",
                    "selector_status": "OK" if arm in {"R3", "R4.1"} else None,
                    "answer_attempt_count": 1,
                    "selector_attempt_count": 1 if arm in {"R3", "R4.1"} else 0,
                    "answer_finish_reason": "stop",
                    "selector_finish_reason": "stop" if arm in {"R3", "R4.1"} else None,
                    "answer_prompt_tokens": 100,
                    "answer_completion_tokens": 20,
                    "selector_prompt_tokens": 80 if arm in {"R3", "R4.1"} else 0,
                    "selector_completion_tokens": 10 if arm in {"R3", "R4.1"} else 0,
                    "prompt_tokens": 180 if arm in {"R3", "R4.1"} else 100,
                    "completion_tokens": 30 if arm in {"R3", "R4.1"} else 20,
                    "known_prompt_tokens": 180 if arm in {"R3", "R4.1"} else 100,
                    "known_completion_tokens": 30 if arm in {"R3", "R4.1"} else 20,
                    "usage_status": "COMPLETE",
                    "usage_complete": True,
                }
            )
    return rows


def test_aggregation_uses_support_groups_for_bootstrap_and_pairwise_wins() -> None:
    rows = _synthetic_rows()
    result = aggregate_rows(rows, samples=200, seed=7)
    assert result["metrics"]["R1"]["cases"] == 8
    assert result["metrics"]["R1"]["answer_f1"] == pytest.approx(0.375)
    for arm in ARMS:
        assert result["metrics"][arm]["answer_f1_grouped_bootstrap_ci_95"][0] <= (
            result["metrics"][arm]["answer_f1"]
        )
        assert result["metrics"][arm]["answer_f1_grouped_bootstrap_ci_95"][1] >= (
            result["metrics"][arm]["answer_f1"]
        )

    comparison = result["paired_comparisons"]["R4.2 - R1"]
    assert comparison["metric"] == "answer_f1"
    assert comparison["paired_cases"] == 8
    assert comparison["source_groups"] == 4
    assert comparison["wins"] + comparison["losses"] + comparison["ties"] == 8
    assert comparison["wins"] == 4
    assert comparison["losses"] == 1
    assert comparison["ties"] == 3
    assert comparison["grouped_bootstrap_ci_95"][0] <= comparison["delta"]
    assert comparison["grouped_bootstrap_ci_95"][1] >= comparison["delta"]
    assert result["paired_comparisons"]["R4.2 - R3"]["metric"] == "answer_f1"
    assert result["paired_comparisons"]["R3 - R1"]["metric"] == "answer_f1"


def test_partial_known_tokens_are_retained_when_selector_fails() -> None:
    rows = _synthetic_rows()
    failed = next(
        row
        for row in rows
        if row["arm"] == "R4.1" and row["query_id"] == "q0"
    )
    failed.update(
        {
            "selector_prompt_tokens": None,
            "selector_completion_tokens": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "known_prompt_tokens": 100,
            "known_completion_tokens": 20,
            "usage_complete": False,
            "usage_status": "PARTIAL",
            "selector_valid": False,
            "status": "ANSWER_ONLY_SELECTOR_ERROR",
        }
    )
    result = aggregate_rows(rows, samples=50, seed=7)
    metrics = result["metrics"]["R4.1"]
    assert metrics["known_prompt_tokens"] == 7 * 180 + 100
    assert metrics["known_completion_tokens"] == 7 * 30 + 20
    assert metrics["answer_prompt_tokens"] == 800
    assert metrics["selector_prompt_tokens"] == 560
    assert metrics["usage_complete_cases"] == 7
    assert metrics["usage_partial_cases"] == 1
    assert metrics["unknown_selector_usage_calls"] == 1
    assert metrics["selector_fallbacks"] == 1


def test_pareto_frontier_and_standalone_svg_render() -> None:
    metrics = {
        "R1": {
            "cases": 10,
            "answer_f1": 0.40,
            "answer_em": 0.20,
            "cost_per_item_cny": "0.0010",
            "total_cost_cny": "0.01",
            "p50_latency_ms": 100.0,
            "p95_latency_ms": 120.0,
            "extra_llm_call_share": 0.0,
            "answer_f1_grouped_bootstrap_ci_95": [0.3, 0.5],
        },
        "R4.1": {
            "cases": 10,
            "answer_f1": 0.45,
            "answer_em": 0.22,
            "cost_per_item_cny": "0.0040",
            "total_cost_cny": "0.04",
            "p50_latency_ms": 110.0,
            "p95_latency_ms": 130.0,
            "extra_llm_call_share": 0.5,
            "answer_f1_grouped_bootstrap_ci_95": [0.35, 0.55],
        },
        "R4.2": {
            "cases": 10,
            "answer_f1": 0.50,
            "answer_em": 0.25,
            "cost_per_item_cny": "0.0030",
            "total_cost_cny": "0.03",
            "p50_latency_ms": 115.0,
            "p95_latency_ms": 135.0,
            "extra_llm_call_share": 0.4,
            "answer_f1_grouped_bootstrap_ci_95": [0.40, 0.60],
        },
        "R3": {
            "cases": 10,
            "answer_f1": 0.52,
            "answer_em": 0.26,
            "cost_per_item_cny": "0.0060",
            "total_cost_cny": "0.06",
            "p50_latency_ms": 120.0,
            "p95_latency_ms": 140.0,
            "extra_llm_call_share": 1.0,
            "answer_f1_grouped_bootstrap_ci_95": [0.42, 0.62],
        },
    }
    pareto = build_pareto(metrics)
    by_arm = {point["arm"]: point for point in pareto["points"]}
    assert by_arm["R1"]["pareto_optimal"] is True
    assert by_arm["R4.2"]["pareto_optimal"] is True
    assert by_arm["R3"]["pareto_optimal"] is True
    assert by_arm["R4.1"]["pareto_optimal"] is False
    assert by_arm["R4.1"]["dominated_by"] == ["R4.2"]
    assert [point["arm"] for point in pareto["frontier"]] == ["R1", "R4.2", "R3"]

    svg_text = render_pareto_svg(pareto)
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")
    assert root.attrib["width"] == "720"
    assert root.attrib["height"] == "440"
    assert svg_text.count("<circle") == 4
    assert "<polyline" in svg_text
    for arm in ARMS:
        assert arm in svg_text
    assert "NaN" not in svg_text and "inf" not in svg_text.lower()
