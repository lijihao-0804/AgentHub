"""Offline SSE fixtures. No provider, database, report files or timers required."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from benchmarks.evaluation.http_stream_probe import frames
from benchmarks.evaluation.live_stream_probe import stream_latency
from benchmarks.evaluation.stream_summary import summarize
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.streaming.sse import event_to_sse


def _stream(parts, final, *, draft=None):
    run = AgentRun(id=uuid4(), status="SUCCEEDED", final_output=final)
    events = [("run.started", {"status": "RUNNING"})]
    rounds = [parts] if draft is None else [[draft], parts]
    for number, chunks in enumerate(rounds, 1):
        events.append(("message.started", {"model_round": number}))
        events.extend(("message.delta", {"delta": chunk}) for chunk in chunks)
        events.append(("message.completed", {"model_round": number, "status": "SUCCEEDED"}))
    events.append(("run.completed", {"status": "SUCCEEDED", "output": final}))
    body = "".join(
        event_to_sse(
            AgentEvent(
                sequence=i,
                type=kind,
                request_id="synthetic",
                run_id=str(run.id),
                agent_version_id="v",
                timestamp=datetime.now(UTC),
                payload=payload,
            )
        )
        for i, (kind, payload) in enumerate(events, 1)
    )

    async def parse():
        response = httpx.Response(200, text=body)
        return [(f, f["sequence"] * 10) async for f in frames(response)]

    return asyncio.run(parse()), run


def _summary(*rows):
    report = dict(status="EXECUTED", cases=rows, calls=[], limitations=[])
    return summarize(SimpleNamespace(read_text=lambda **_: json.dumps(report)))["groups"]


def _row(parts, final, **kwargs):
    observed, run = _stream(parts, final, **kwargs)
    return dict(
        group="direct_answer",
        status=run.status,
        server_timing={"server_ttft_ms": 8},
        http_duration_ms=100,
        **stream_latency(observed, run),
    )


@pytest.mark.parametrize("blank", [" \n", "\u200b", "\ufeff", "\u2060", "\u2800", "\u0301"])
def test_first_visible_after_invisible_delta(blank):
    row = _row([blank, "答", "案"], blank + "答案")
    assert row["answer_accepted"] is True
    assert row["client_ttft_ms"] == 40
    assert row["raw_client_ttft_ms"] == 30
    assert "答案" not in json.dumps(row, ensure_ascii=False)
    group = _summary(row)["direct_answer_cold_first"]
    assert group["metrics"]["client_ttft_ms"]["p50"] == 40
    assert group["metrics"]["server_ttft_ms"]["p50"] is None
    assert group["raw_metrics"]["server_ttft_ms"]["p50"] == 8
    assert group["raw_metrics"]["client_ttft_ms"]["p50"] == 30
    invisible = _row([blank], blank)
    assert invisible["client_ttft_ms"] is None
    assert invisible["answer_accepted"] is False


def test_only_verified_answers_contribute_to_all_success_percentiles():
    good = _row(["✅", "好"], "✅好")
    draft = _row(["结果"], "结果", draft="草稿")
    mismatch = _row(["结果"], "结果。")
    assert (
        draft["answer_rejection_reason"] == mismatch["answer_rejection_reason"] == "final_mismatch"
    )
    failed = dict(good, status="FAILED", client_ttft_ms=2)
    old = dict(group="direct_answer", status="SUCCEEDED", client_ttft_ms=1, http_duration_ms=1)
    warm = _summary(good, draft, mismatch, failed, old, good)["direct_answer_warm"]
    assert (warm["count"], warm["accepted_count"], warm["unverified_count"]) == (5, 1, 1)
    assert warm["raw_metrics"]["client_ttft_ms"]["known"] == 5
    for field, value in (("client_ttft_ms", 30), ("server_ttft_ms", 8), ("http_duration_ms", 100)):
        assert warm["metrics"][field] == dict(known=1, missing=0, p50=value, p95=value)


def test_matching_concatenation_cannot_promote_an_earlier_round_draft():
    row = _row(["案"], "答案", draft="答")
    assert row["answer_rejection_reason"] == "earlier_round_draft"
    assert not row["answer_accepted"]
    assert _row(["答案"], "答案", draft="")["answer_accepted"]


def test_null_server_timing_and_legacy_approval():
    good = dict(_row(["!"], "!"), server_timing=None)
    approval = dict(
        group="approval_wait",
        status="WAITING_APPROVAL",
        client_ttft_ms=None,
        server_timing=None,
        http_duration_ms=25,
    )
    groups = _summary(approval, good)
    assert groups["direct_answer_cold_first"]["count"] == 0
    assert groups["approval_wait"]["raw_metrics"]["http_duration_ms"]["p95"] == 25
    assert groups["approval_wait"]["metrics"]["http_duration_ms"]["p95"] is None
    metrics = groups["direct_answer_warm"]["metrics"]
    assert metrics["server_ttft_ms"]["missing"] == 1
    assert metrics["client_ttft_ms"]["p95"] == 30


def test_terminal_and_persisted_run_are_independent_checks():
    observed, run = _stream(["answer"], "answer")
    assert not stream_latency(observed[:-1], run)["answer_accepted"]
    assert not stream_latency(observed + observed[-1:], run)["answer_accepted"]
    run.final_output = "changed"
    assert not stream_latency(observed, run)["answer_accepted"]
    run.final_output = "answer"
    observed[-1][0]["payload"]["output"] = "different"
    assert not stream_latency(observed, run)["answer_accepted"]
    observed[-1][0]["payload"]["output"] = "answer"
    run.status = "FAILED"
    assert not stream_latency(observed, run)["answer_accepted"]
    run.status = "SUCCEEDED"
    observed[2][0]["run_id"] = str(uuid4())
    assert not stream_latency(observed, run)["answer_accepted"]
