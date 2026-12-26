"""Synthetic receipt arithmetic and PostgreSQL compilation, no engine."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect

from packages.feedback import coverage


def _session(policy=None):
    async def stream(query):
        if "linked" in query.selected_columns:
            yield SimpleNamespace(
                revoked=False,
                linked=True,
                model="SUCCEEDED",
                event="run.completed",
                status="SUCCEEDED",
                private_field="hidden",
            )

    return SimpleNamespace(
        no_autoflush=nullcontext(),
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: policy)),
        stream=AsyncMock(side_effect=stream),
    )


async def _report(session, policy_id):
    end = datetime.now(UTC)
    return await coverage.online_coverage(
        session, uuid4(), policy_id=policy_id, start=end - timedelta(days=1), end=end
    )


@pytest.mark.asyncio
async def test_no_policy_skips_both_ordinary_queries_and_reports_coach():
    session = _session()
    result = await _report(session, None)
    session.execute.assert_not_awaited()
    session.stream.assert_awaited_once()
    assert result["ordinary"] is None
    assert result["coach"]["eligible"] == result["coach"]["judgeable"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [uuid4(), "", False])
async def test_unknown_policy_cannot_fall_back_to_coach_only(invalid):
    session = _session()
    with pytest.raises(ValueError, match="Active online policy required"):
        await _report(session, invalid)
    session.stream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {"scorer_ids": ["private_field", "latency", {"hidden": True}]},
        {"private_field": True, "latency": True},
    ],
)
async def test_report_keys_are_closed_even_with_custom_policy_fields(config):
    policy = SimpleNamespace(
        salt="hidden", published_at=datetime.now(UTC), sample_rate_bps=10000, scorers=config
    )
    result = await _report(_session(policy), uuid4())
    common = {"eligible", "sampled", "dispatched", "judgeable", "lost", "failed"}
    assert set(result) == {"ordinary", "coach", "basis"}
    assert set(result["ordinary"]) == common | {
        "eligible_threads",
        "sampled_threads",
        "run_failed",
        "scored",
        "unfinished",
        "mismatched",
        "feedback",
        "independent_review",
        "available_by_scorer",
    }
    assert result["ordinary"]["available_by_scorer"] == {"latency": 0}
    assert set(result["coach"]) == common | {"unlinked", "revoked", "cancelled", "needs_attention"}
    assert set(result["basis"]) == {
        "ordinary",
        "coach",
        "lost",
        "simulated_expert_votes",
        "human_expert_votes",
    }
    assert not any(marker in json.dumps(result) for marker in ("private_field", "hidden"))


def test_cluster_sampling_and_missing_receipts_are_distinct_from_scoring():
    workspace, thread = uuid4(), uuid4()
    bucket = coverage.inclusion_bucket(
        salt="test", workspace_id=str(workspace), thread_id=str(thread)
    )
    policy = SimpleNamespace(salt="test", sample_rate_bps=bucket + 1)
    out = coverage._ordinary_counts(["latency", "answer_correctness", "empty_output"])

    def account(**changes):
        data = dict(
            thread_id=thread,
            status="SUCCEEDED",
            id=uuid4(),
            included=True,
            inclusion_bucket=bucket,
            sample_thread=str(thread),
            state="SCORED",
            scores={},
            feedback=False,
            independent_review=False,
        )
        coverage._ordinary_row(
            out,
            SimpleNamespace(**(data | changes)),
            workspace,
            policy,
            first_in_thread=not out["eligible"],
        )

    available = {"status": "AVAILABLE", "value": 1}
    account(scores={"latency": available, "empty_output": available}, feedback=True)
    account(scores={"answer_correctness": available, "simulated_expert": available})
    account(scores={"latency": {"status": "NOT_AVAILABLE", "value": 1}})
    account(id=None)
    account(sample_thread=str(uuid4()))
    account(inclusion_bucket=bucket + 1)
    account(state="SAMPLED")
    account(state="FAILED", status="FAILED")
    policy.sample_rate_bps = bucket
    account(id=None)
    assert (out["eligible"], out["sampled"], out["dispatched"]) == (9, 8, 5)
    assert out["eligible_threads"] == out["sampled_threads"] == 1
    assert (out["lost"], out["mismatched"], out["unfinished"]) == (3, 2, 1)
    assert (out["failed"], out["run_failed"], out["scored"], out["judgeable"]) == (1, 1, 3, 1)
    assert out["available_by_scorer"] == {"latency": 1, "empty_output": 1, "answer_correctness": 0}
    assert out["feedback"] == 1 and not out["independent_review"]


@pytest.mark.parametrize("value", [True, "1", -1, float("inf"), None])
def test_invalid_observation_never_counts(value):
    assert not coverage._available({"latency": dict(status="AVAILABLE", value=value)}, "latency")


def test_coach_terminal_requires_current_binding_and_matching_receipts():
    out = coverage._coach_counts()
    for change in [
        {},
        dict(revoked=True),
        dict(linked=False),
        dict(model=None),
        dict(event=None),
        dict(status="FAILED", event="run.failed", model="FAILED"),
        dict(status="CANCELLED", event="run.cancelled", model=None),
        dict(status="NEEDS_ATTENTION", event="run.failed"),
    ]:
        row = dict(
            revoked=False, linked=True, model="SUCCEEDED", event="run.completed", status="SUCCEEDED"
        )
        coverage._coach_row(out, SimpleNamespace(**(row | change)))
    assert out == dict(
        eligible=6,
        sampled=6,
        dispatched=4,
        judgeable=1,
        failed=1,
        lost=2,
        unlinked=1,
        revoked=1,
        cancelled=1,
        needs_attention=1,
    )


def test_coverage_does_not_project_content_or_event_payloads():
    ws, now = uuid4(), datetime.now(UTC)
    for query in (
        coverage._ordinary_query(ws, uuid4(), now, now),
        coverage._coach_query(ws, now, now),
    ):
        sql = str(query.compile(dialect=dialect()))
        for column in (
            "input_text",
            "final_output",
            "user_input",
            "payload",
            "comment",
            "corrected_answer",
        ):
            assert column not in sql
        assert "is_evaluation IS false" in sql
        assert "evaluation_run_bindings" in sql
