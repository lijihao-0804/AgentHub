import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e import p1_07_control as control
from benchmarks.experiments.e4_rag_e2e import p1_07_per_hop_rerank as r6


def _scope():
    source = json.loads(control.DEFAULT_SCOPE.read_text(encoding="utf-8"))
    history_id = source["historical_diagnosis"]["query_ids"][0]
    fresh_id = source["fresh_confirmation"]["query_ids"][0]
    return {
        "historical_diagnosis": {
            "query_ids": [history_id],
            "pilot_query_ids": [history_id],
            "support_group_by_query": {history_id: "history-group"},
            "by_hop": {3: 1},
        },
        "fresh_confirmation": {
            "query_ids": [fresh_id],
            "pilot_query_ids": [fresh_id],
            "support_group_by_query": {fresh_id: "fresh-group"},
            "by_hop": {2: 1},
        },
    }


def test_content_free_trial_drops_raw_provider_and_prompt_fields():
    row = {
        "run_id": "r1",
        "cohort": "fresh_confirmation",
        "query_id": "q1",
        "group_id": "g1",
        "arm": "R6a",
        "answer_f1": 1.0,
        "raw_common_candidate_pool_complete_evidence": True,
        "fused_shortlist_complete_evidence": False,
        "model_visible_complete_evidence_coverage": False,
        "standalone_latency_ms": 123.4,
        "raw_reply": "private answer body",
        "prompt": "private prompt",
        "stages": {
            "answer": {
                "receipt_key": "r1/fresh_confirmation/q1/R6a/answer",
                "prompt_tokens": 25,
                "content": "private answer body",
                "occupied_cny": "0.001",
            }
        },
    }
    safe = control.content_free_trial(row)
    serialized = json.dumps(safe, ensure_ascii=False)
    assert "private answer body" not in serialized
    assert "private prompt" not in serialized
    assert "raw_reply" not in safe and "prompt" not in safe
    assert safe["raw_common_candidate_pool_complete_evidence"] is True
    assert safe["fused_shortlist_complete_evidence"] is False
    assert safe["model_visible_complete_evidence_coverage"] is False
    assert safe["standalone_latency_ms"] == 123.4
    assert safe["ledger_key_group"] == {
        "run_id": "r1",
        "cohort": "fresh_confirmation",
        "query_id": "q1",
        "arms": ["R6a"],
        "stages": ["answer"],
    }


def test_ledger_accounting_includes_unknown_holds_and_pending_reservations():
    events = [
        {"event": "reserve", "key": "a", "logical_key": "r/h/q/R1/answer", "amount": "0.01"},
        {
            "event": "settle",
            "key": "a",
            "logical_key": "r/h/q/R1/answer",
            "cost_cny": "0.002",
            "input_tokens": 50,
            "output_tokens": 10,
        },
        {"event": "reserve", "key": "b", "logical_key": "r/f/q/R6/answer", "amount": "0.02"},
        {
            "event": "locked_no_retry",
            "key": "b",
            "logical_key": "r/f/q/R6/answer",
            "cost_cny": "0.02",
            "status": "ERROR_UNKNOWN",
        },
        {"event": "reserve", "key": "c", "logical_key": "r/f/q/R6b/answer", "amount": "0.03"},
    ]
    totals = control.ledger_accounting(events)
    assert totals["physical_attempts_reserved"] == 3
    assert totals["physical_attempts_settled"] == 1
    assert totals["physical_attempts_locked"] == 1
    assert totals["pending_attempts"] == 1
    assert totals["prompt_tokens"] == 50
    assert totals["completion_tokens"] == 10
    assert Decimal(totals["occupied_cny"]) == Decimal("0.052")


def test_frozen_run_is_idempotent_and_rejects_changed_manifest(tmp_path):
    scope = _scope()
    manifest = {
        "run_id": "offline-run",
        "build_sha": "build",
        "scope_sha256": "scope-hash",
        "score_files": {},
    }
    summary = control.initialize_run(tmp_path / "run", manifest, scope)
    assert summary["status"] == "PREPARED_NO_PROVIDER_CALLS"
    assert control.initialize_run(tmp_path / "run", manifest, scope) == summary
    with pytest.raises(ValueError, match="manifest or frozen scope differs"):
        control.initialize_run(tmp_path / "run", {**manifest, "build_sha": "changed"}, scope)


def test_preflight_binds_frozen_manifest_and_returns_no_dispatch_claim(tmp_path):
    scope = _scope()
    pool_path = tmp_path / "pool.json"
    pool_path.write_text("{}", encoding="utf-8")
    manifest = {
        "run_id": "preflight-run",
        "build_sha": "build",
        "scope_sha256": control.scope_builder.e45.canonical_sha256(scope),
        "scope_artifact_sha256": "unused-source-artifact-hash",
        "budget_cap_cny": "8",
        "historical_baseline": {
            "summary_sha256": control.sha256_file(control.BASELINE_SUMMARY),
            "scores_sha256": control.sha256_file(control.BASELINE_SCORES),
            "private_ledger_sha256": control.sha256_file(control.BASELINE_PRIVATE_LEDGER),
        },
        "historical_pool_provenance": {
            "path": str(pool_path),
            "sha256": control.sha256_file(pool_path),
        },
        "pilot_query_ids": {
            cohort: scope[cohort]["pilot_query_ids"]
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
    }
    control.initialize_run(tmp_path / "run", manifest, scope)
    result = control.preflight_run(tmp_path / "run", exposure_marker=tmp_path / "exposure.json")
    assert result["status"] == "PREFLIGHT_OK"
    assert result["fresh_exposure_marker"] == "not_claimed"
    assert result["provider_calls_made_by_preflight"] == 0


def test_pilot_gate_requires_all_logical_stages_and_projects_retry_reserve():
    scope = _scope()
    assert control._planned_calls("historical_diagnosis", 1) == 4
    assert ("R6b", "selection") in control._pilot_stage_names("historical_diagnosis")
    events = []
    for cohort, query_id in (
        ("historical_diagnosis", scope["historical_diagnosis"]["query_ids"][0]),
        ("fresh_confirmation", scope["fresh_confirmation"]["query_ids"][0]),
    ):
        for arm, stage in control._pilot_stage_names(cohort):
            key = r6.logical_call_key("run", cohort, query_id, arm, stage)
            event_key = key + "#attempt=0"
            events.extend(
                [
                    {
                        "event": "reserve",
                        "key": event_key,
                        "logical_key": key,
                        "attempt": 0,
                        "amount": "0.01",
                    },
                    {
                        "event": "settle",
                        "key": event_key,
                        "logical_key": key,
                        "cost_cny": "0.001",
                        "input_tokens": 10,
                        "output_tokens": 10,
                    },
                ]
            )
    gate = control.pilot_cost_gate(events=events, scope=scope)
    assert gate["status"] == "PASS"
    assert gate["future_first_attempts"] == 0
    assert Decimal(gate["occupied_cny"]) > 0
    missing_stage_gate = control.pilot_cost_gate(events=events[:-2], scope=scope)
    assert missing_stage_gate["status"] == "PILOTS_INCOMPLETE"

    without_r6b_selector = [
        event
        for event in events
        if event.get("logical_key")
        != r6.logical_call_key(
            "run",
            "historical_diagnosis",
            scope["historical_diagnosis"]["query_ids"][0],
            "R6b",
            "selection",
        )
    ]
    assert control.pilot_cost_gate(events=without_r6b_selector, scope=scope)["status"] == (
        "PILOTS_INCOMPLETE"
    )


@pytest.mark.asyncio
async def test_durable_pilot_and_terminal_summaries_use_mock_provider_only(tmp_path, monkeypatch):
    scope_file = json.loads(control.DEFAULT_SCOPE.read_text(encoding="utf-8"))
    history_id = scope_file["historical_diagnosis"]["query_ids"][0]
    fresh_id = scope_file["fresh_confirmation"]["query_ids"][0]
    scope = {
        "historical_diagnosis": {
            "query_ids": [history_id],
            "pilot_query_ids": [history_id],
            "support_group_by_query": {history_id: "hg"},
            "by_hop": {3: 1},
        },
        "fresh_confirmation": {
            "query_ids": [fresh_id],
            "pilot_query_ids": [fresh_id],
            "support_group_by_query": {fresh_id: "fg"},
            "by_hop": {2: 1},
            "query_ids_sha256": "fresh-scope-hash",
            "pilot_query_ids_sha256": "fresh-pilot-hash",
        },
    }
    output = tmp_path / "run"
    output.mkdir()
    monkeypatch.setattr(control.r6, "load_historical_baselines", lambda *_: [])
    summary = {
        "run_id": "mock-run",
        "build_sha": "build",
        "status": "RUNNING",
        "cohorts": {
            cohort: {"status": "NOT_RUN", "pilot_query_ids": scope[cohort]["pilot_query_ids"]}
            for cohort in scope
        },
    }
    trial_rows = {cohort: [] for cohort in scope}
    manifest = {
        "run_id": "mock-run",
        "build_sha": "build",
        "historical_baseline": {"run_id": "e46-baseline", "scores_sha256": "scores"},
    }
    monkeypatch.setattr(control, "EXPOSURE_MARKER", tmp_path / "exposure.json")

    class Engine:
        def encode(self, chunks):
            return chunks

        def recall(self, question, chunks, vectors):
            return chunks

        def rerank(self, question, chunks):
            return [
                dict(chunk, rerank_score=float(len(chunks) - index))
                for index, chunk in enumerate(chunks)
            ]

    calls = []

    def handler(request):
        payload = json.loads(request.content)
        calls.append(request.url.host)
        system = payload["messages"][0]["content"].casefold()
        if payload["max_tokens"] == 256 and "decompose" in system:
            content = '["Find the first fact", "Find the second fact"]'
        elif payload["max_tokens"] == 256:
            content = '{"query":"Find the bridge entity"}'
        elif "select up to five complementary passages" in system:
            content = '{"ids":[0]}'
        else:
            content = '{"answer":"Paris","unanswerable":false,"cited_chunk_ids":[]}'
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 35, "completion_tokens": 10},
            },
        )

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://mock.invalid/v1/"
    )
    units = {
        query_id: [
            {
                "document_id": f"{query_id}::paragraph::{index}",
                "ordinal": index,
                "title": f"Source {index}",
                "text": f"Paris fictional fact number {index}.",
            }
            for index in range(5)
        ]
        for query_id in (history_id, fresh_id)
    }
    gold = {
        query_id: {"answers": ["Paris"], "documents": [f"{query_id}::paragraph::0"], "hops": 2}
        for query_id in (history_id, fresh_id)
    }
    queries = {query_id: {"query": "Which place is named?"} for query_id in units}
    generation, selection = control.prior._validated_configs()
    with (output / r6.METER_EVENT_FILENAME).open("x", encoding="utf-8") as stream:
        durable_stream = control._FlushOnWrite(stream)
        meter = control.prior.P1Meter(durable_stream, [], ceiling=r6.CAP)
        try:
            result = await control._run_phases(
                client,
                Engine(),
                asyncio.Lock(),
                meter,
                durable_stream,
                output,
                manifest,
                scope,
                summary,
                trial_rows,
                queries,
                units,
                gold,
                generation,
                selection,
            )
        finally:
            await client.aclose()

    assert result["status"] == "SUCCEEDED"
    assert len(calls) == 14
    assert set(calls) == {"mock.invalid"}
    assert result["budget"]["physical_attempts_settled"] == 14
    assert (
        len(json.loads((output / r6.SUMMARY_FILENAME).read_text(encoding="utf-8"))["results"]) == 2
    )
    for cohort in scope:
        saved = [
            json.loads(line)
            for line in (output / f"trials-{cohort}.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert all("content" not in json.dumps(row) and "raw_reply" not in row for row in saved)
    assert (
        json.loads((tmp_path / "exposure.json").read_text(encoding="utf-8"))["run_id"] == "mock-run"
    )
