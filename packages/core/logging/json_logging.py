from __future__ import annotations

import json
import logging
import math
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from packages.core.errors.exceptions import AgentHubError
from packages.core.redaction import redact_value

request_id_var: ContextVar[str | None] = ContextVar("agenthub_request_id", default=None)
trace_id_var: ContextVar[str | None] = ContextVar("agenthub_trace_id", default=None)

# Only reviewed event names may cross the log boundary. A preformatted
# message can contain business data even without args or exc_info.
_EVENTS = frozenset(
    """
agent_cancel_event_failed agent_model_stream_close_failed agent_prepare_database_failed
agent_prepare_failed agent_run_event_completeness_unknown agent_run_event_dropped
agent_run_event_persist_failed agent_run_event_wakeup_failed agent_run_event_wakeup_publish_failed
agent_run_event_wakeup_subscribe_failed agent_run_failed agent_run_stream_grace_expired
agent_run_stream_pump_failed agent_run_stream_subscriber_dropped agent_stream_failed
agent_stream_producer_failed agent_stream_terminal_persistence_failed agent_summary_database_failed
agent_summary_failed agent_summary_not_available agent_trace_end_failed agent_trace_start_failed
agenthub_telemetry_configuration_invalid agenthub_trace_span approval_checkpoint_read_failed
approval_history_checkpoint_verification_failed approval_reconciliation_failed
deadline_approval_reconciliation_required dependency_probe_failed evaluation_case_failed
evaluation_cleanup_unavailable evaluation_heartbeat_unavailable
evaluation_reconciliation_enqueue_failed
evaluation_trace_end_failed evaluation_trace_start_failed expired_run_reconciliation_failed
knowledge_evidence_record_failed knowledge_ingestion_database_failure
knowledge_ingestion_enqueue_failed
knowledge_ingestion_lease_unconfirmed knowledge_ingestion_reconciliation_enqueue_failed
knowledge_ingestion_worker_error knowledge_model_warm_failed knowledge_retrieval_failed
knowledge_trace_end_failed knowledge_trace_start_failed local_experiment_response_settlement_failed
local_summary_experiment_settlement_failed local_summary_experiment_unknown_note_failed
memory_extraction_claim_failed memory_extraction_completed memory_extraction_context_lookup_failed
memory_extraction_enqueue_failed memory_extraction_failed
memory_extraction_failure_bookkeeping_failed
memory_extraction_local_embedding_unavailable memory_extraction_reconcile_enqueue_failed
memory_extraction_unparseable memory_touch_failed model_provider_stream_close_failed
online_evaluation_enqueue_failed search_evidence_budget_clamped_to_runtime_pool
semantic_text_scorer_failed_falling_back subagent_wakeup_unavailable summary_prewarm_enqueue_failed
thread_history_evidence_unavailable thread_history_search_failed
thread_history_transcript_unavailable
tool_audit_failed tool_handler_failed tool_runtime_failed tool_trace_end_failed
tool_trace_start_failed
unhandled_request_error wiki_enqueue_failed
""".split()
)
_SPANS = frozenset(
    """
api.request worker.task langgraph.run mcp.call qdrant.request agent.run agent.context_budget
model.generate tool.execute knowledge.retrieve knowledge.rerank knowledge.qa.output_normalized
knowledge.qa.output_failure evaluation.experiment.run evaluation.case other
""".split()
)
_IDS = {
    "request_id",
    "trace_id",
    "span_id",
    "run_id",
    "agent_run_id",
    "workspace_id",
    "correlation_id",
    "task_id",
    "approval_id",
    "action_id",
    "experiment_id",
    "job_id",
}
_METRICS = {
    "latency_ms",
    "token_count",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "duration_ms",
    "count",
    "status_code",
}
_REDACTED = "***REDACTED***"
_MODEL_TIMES = frozenset(
    {
        "context_build_ms",
        "gateway_prepare_ms",
        "connection_wait_ms",
        "response_headers_ms",
        "first_reasoning_ms",
        "first_content_ms",
        "total_ms",
        "output_tokens_per_second",
    }
)
_MODEL_ENUMS = {
    "operation": {"generate", "stream"},
    "gateway_adapter": {"native", "litellm"},
    "reasoning_mode": {"default", "off", "low", "high", "auto"},
    "transport_failure": {"timeout", "protocol"},
}


def _model_metadata(fields: dict[str, Any]) -> dict[str, Any]:
    """Second, closed allowlist at the sink. Never accept model aliases or deltas."""
    result: dict[str, Any] = {}
    for key in _MODEL_TIMES:
        value = fields.get(key)
        if type(value) in (int, float) and 0 <= value < 2**63:
            result[key] = value
    for key, allowed in _MODEL_ENUMS.items():
        value = fields.get(key)
        if type(value) is str and value in allowed:
            result[key] = value
    digest = fields.get("gateway_signature")
    if type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest):
        result["gateway_signature"] = digest
    for key in ("attempt_count", "cached_tokens"):
        value = fields.get(key)
        if type(value) is int and 0 <= value < 2**63:
            result[key] = value
    for key in ("fallback_used", "output_limit_reached", "connection_reused"):
        if type(fields.get(key)) is bool:
            result[key] = fields[key]
    return result


def _identifier(value: Any) -> str | None:
    if type(value) is UUID:
        return str(value)
    if type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", value):
        # UUIDs and OTel IDs can contain long digit runs resembling phone numbers.
        if re.fullmatch(r"[a-fA-F0-9]{16}|[a-fA-F0-9]{32}|[a-fA-F0-9-]{36}", value):
            return value
        if redact_value(value) == value:
            return value
    return None


def _metadata(fields: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in fields.items():
        if type(key) is not str:
            continue
        if key in _IDS:
            if identifier := _identifier(value):
                result[key] = identifier
        elif key in {"error_code", "failure_code", "code"}:
            if type(value) is str and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", value):
                result[key] = value
        elif key in _METRICS and (
            type(value) is int
            and 0 <= value < 2**63
            or type(value) is float
            and math.isfinite(value)
        ):
            result[key] = value
        elif key == "span" and type(value) is str and value in _SPANS:
            result[key] = value
        elif (
            key == "status"
            and type(value) is str
            and value in {"ok", "error", "cancelled", "failed"}
        ):
            result[key] = value
        elif key == "dependency" and type(value) is str and value in {"postgres", "redis"}:
            result[key] = value
        elif (
            key == "estimated_cost" and type(value) is str and re.fullmatch(r"[0-9.]{1,40}", value)
        ):
            result[key] = value
        elif key == "currency" and type(value) is str and re.fullmatch("[A-Z]{3}", value):
            result[key] = value
        elif key == "ordinary" and type(value) is str and value in {"visible", "hidden"}:
            result[key] = value
        elif key in {
            "password",
            "api_key",
            "authorization",
            "token",
            "secret",
            "cookie",
            "credential",
        }:
            result[key] = _REDACTED
        elif depth < 4 and key in {"trace_span", "details", "nested", "items", "metadata"}:
            if type(value) is dict:
                result[key] = _metadata(value, depth + 1)
                if (
                    key == "trace_span"
                    and type(value.get("span")) is str
                    and value["span"] in ("model.generate", "model.empty_response")
                ):
                    result[key].update(_model_metadata(value))
            elif type(value) in (tuple, list):
                result[key] = [
                    _metadata(item, depth + 1) for item in value[:32] if type(item) is dict
                ]
    return result


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Never call getMessage, formatException, or a fallback str/repr on extras.
        payload = _metadata(record.__dict__)
        payload.update(
            timestamp=datetime.now(UTC).isoformat(),
            level=record.levelname,
            logger=record.name,
            message=record.msg if type(record.msg) is str and record.msg in _EVENTS else _REDACTED,
        )
        if request_id := _identifier(request_id_var.get()):
            payload["request_id"] = request_id
        if trace_id := _identifier(trace_id_var.get()):
            payload["trace_id"] = trace_id
        category = getattr(record, "exception_type", None)
        if record.exc_info and (exc := record.exc_info[1]) is not None:
            category = type(exc).__name__
            if isinstance(exc, AgentHubError):
                payload.update(_metadata({"error_code": exc.code}))
            elif isinstance(exc, SQLAlchemyError) and type(exc.code) is str:
                if re.fullmatch("[a-z0-9]{4}", exc.code):
                    payload.setdefault("error_code", exc.code)
        if type(category) is str and re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,95}", category):
            payload["exception"] = category
        return json.dumps(payload, ensure_ascii=False)


class AccessLogPathFilter(logging.Filter):
    """Uvicorn includes raw search terms in the request target by default."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            client, method, target, protocol, status = args
            record.args = (client, method, target.partition("?")[0], protocol, status)
            record.status_code = status
        return True


_access_path_filter = AccessLogPathFilter()


def configure_logging(level: str = "INFO") -> None:
    logging.getLogger("uvicorn.access").addFilter(_access_path_filter)
    # Uvicorn's default handlers do not propagate to root. In particular it
    # logs exceptions again after Starlette has sent our safe 500 response.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for server_handler in logging.getLogger(name).handlers:
            server_handler.setFormatter(JsonFormatter())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
