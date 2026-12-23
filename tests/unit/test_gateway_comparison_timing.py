"""Synthetic stream receipts, verified per-case grades and the comparison DTO."""

from uuid import uuid4

import pytest

from apps.api.routes.evaluation_v2 import GatewayComparisonResponse, GatewayComparisonRow
from packages.core.config.settings import Settings
from packages.evaluation.gateway_report import gateway_report
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.models import EvaluationExperimentCaseResult
from tests.unit.test_g3_gateway_comparison import _call, _case, _row
from tests.unit.test_gateway_report_grades import source as source


@pytest.fixture(autouse=True)
def _use_default_settings(monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def test_call_denominator_and_paired_percentiles_survive_response_model():
    row = _row(
        _case(
            _call(first_reasoning_ms=100, first_content_ms=110, connection_reused=True),
            _call(first_reasoning_ms=1, first_content_ms=101, connection_reused=False),
            _call(operation="generate", first_content_ms=2, connection_reused=True),
        ),
        _case(_call(first_reasoning_ms=9, status="error", failure_code="MODEL_TIMEOUT")),
    )
    dto = GatewayComparisonRow(run_id=uuid4(), variant_id=uuid4(), **row)
    assert (dto.cases, dto.stream_n, dto.content_n) == (2, 3, 2)
    assert (dto.reasoning_n, dto.reasoning_to_content_n) == (3, 2)
    assert dto.reasoning_to_content_p50_ms == 55
    assert dto.reasoning_to_content_p95_ms == pytest.approx(95.5)
    assert (dto.connection_reused_n, dto.connection_n) == (1, 2)
    assert dto.by_mode[0].mode == "low" and dto.by_mode[0].stream_n == 3
    assert dto.by_mode[0].reasoning_to_content_p95_ms == dto.reasoning_to_content_p95_ms


def test_only_observed_modes_and_valid_pairs_or_explicit_connections_count():
    row = _row(
        _case(
            _call(
                reasoning_mode="off",
                first_content_ms=3,
                connection_wait_ms=0,
                output_tokens_per_second=50,
            ),
            _call(first_content_ms=4, first_reasoning_ms=5, connection_reused=1),
            _call(first_reasoning_ms=0, first_content_ms=0, connection_reused=False),
            _call(reasoning_mode="high", first_reasoning_ms=1),
            _call(reasoning_mode="high", first_content_ms=10),
            _call(reasoning_mode="default", first_content_ms=1),
            _call(reasoning_mode="auto", first_content_ms=False, connection_reused="false"),
            _call(reasoning_mode="private-label", transport_failure="private-value"),
        )
    )
    buckets = {s["mode"]: s for s in row["by_mode"]}
    assert list(buckets) == ["off", "low", "high", "default", "unknown"]
    assert buckets["unknown"]["stream_n"] == 2 and buckets["unknown"]["content_n"] == 0
    assert buckets["off"]["connection_wait_p50_ms"] == 0
    assert buckets["off"]["tokens_per_second"] == 50
    assert buckets["high"]["tokens_per_second"] is None
    assert buckets["off"]["connection_n"] is None
    assert buckets["low"]["reasoning_to_content_n"] == 1
    assert buckets["low"]["reasoning_to_content_p95_ms"] == 0
    assert buckets["high"]["reasoning_to_content_n"] == 0
    assert buckets["high"]["reasoning_to_content_p50_ms"] is None
    assert row["connection_reused_n"] == 0 and row["connection_n"] == 1
    assert "private-" not in repr(row)


@pytest.mark.parametrize("fault", ["timeout", "protocol", None, "other", True])
def test_transport_evidence_is_per_case_and_never_guessed_from_unknown(fault):
    call = _call(status="error", failure_code="UNKNOWN_OUTCOME", transport_failure=fault)
    case = _case(call, {**call, "failure_code": "MODEL_STREAM_INTERRUPTED"})
    case.observed_agent_failure_code = "UNKNOWN_OUTCOME"
    row = _row(case)
    assert row["failures"] == 1
    expected = {"timeout": (1, 0), "protocol": (0, 1)}.get(fault, (None, None))
    assert (row["timeouts"], row["protocol_errors"]) == expected


def test_legacy_causes_preserve_specific_codes_and_leave_ambiguous_terminal_unknown():
    interrupted = _case(_call())
    interrupted.observed_agent_failure_code = "MODEL_STREAM_INTERRUPTED"
    row = _row(interrupted)
    assert row["timeouts"] is row["protocol_errors"] is None
    explicit = _case(
        _call(failure_code="MODEL_TIMEOUT", transport_failure="timeout"),
        _call(failure_code="MODEL_BAD_RESPONSE"),
    )
    row = _row(explicit)
    assert row["timeouts"] == row["protocol_errors"] == 1


def test_legacy_absent_receipts_do_not_fabricate_stream_measurements():
    row = _row(_case())
    assert row["by_mode"] == []
    assert row["stream_n"] is row["connection_n"] is row["reasoning_n"] is None
    assert row["timeouts"] is row["protocol_errors"] is None
    legacy = {k: v for k, v in row.items() if GatewayComparisonRow.model_fields[k].is_required()}
    dto = GatewayComparisonRow(run_id=uuid4(), variant_id=uuid4(), **legacy)
    assert dto.by_mode == [] and dto.stream_n is None


@pytest.mark.asyncio
async def test_mode_grading_respects_verified_case_ids_and_skips_mixed_cases(source):
    cases = source.db.query(EvaluationExperimentCaseResult).all()
    for case in cases:
        case.observation = {
            **case.observation,
            "timing": _case(_call(), _call()).observation["timing"],
        }
    cases[0].observation["timing"]["gateway_calls"][1]["reasoning_mode"] = "high"
    source.db.flush()

    async def read():
        report = await gateway_report(
            source.session,
            workspace_id=source.run.workspace_id,
            run_ids=[source.run.id],
            production_version_id=None,
        )
        return GatewayComparisonResponse.model_validate(report).rows

    # Self-reported PASS is not a grade, either in the total or in any bucket.
    assert all(b.graded is None for row in await read() for b in row.by_mode)
    await ScoringRunService(source.session).execute_rescore(
        workspace_id=source.run.workspace_id, scoring_run_id=source.score.id
    )
    rows = {row.variant_id: row for row in await read()}
    mixed, single = (rows[c.experiment_variant_id] for c in cases)
    assert mixed.graded == 1 and len(mixed.by_mode) == 2
    assert all(b.graded is b.correct is None for b in mixed.by_mode)
    assert single.by_mode[0].stream_n == 2
    assert single.by_mode[0].graded == single.graded == 1
    assert single.by_mode[0].correct == single.correct
