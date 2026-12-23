"""Content-free comparison of one frozen variant and its persisted receipts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from packages.evaluation.metrics import percentile
from packages.evaluation.models import EvaluationExperimentCaseResult, PricingSnapshot
from packages.evaluation.pricing import price_aggregate_usage
from packages.observability.timing import _gateway_fields

_Row = Mapping[str, Any]
_STREAM_MODES = ("off", "low", "high", "default", "unknown")
_ANSWER_SCORERS = (
    "EXACT_MATCH",
    "NORMALIZED_MATCH",
    "NUMERIC_TOLERANCE",
    "FACT_VERIFICATION",
)


def _mapping(value: Any) -> _Row:
    return value if isinstance(value, Mapping) else {}


def _records(value: Any) -> list[_Row]:
    return [_mapping(item) for item in value] if isinstance(value, list) else []


def _calls(observation: _Row) -> list[_Row]:
    timing = _mapping(observation.get("timing"))
    calls = []
    for call in _records(timing.get("gateway_calls")):
        fields = _gateway_fields(
            call, status=call.get("status"), failure_code=call.get("failure_code")
        )
        if call.get("failure_code") in ("EVALUATION_CASE_TIMEOUT", "MODEL_OUTPUT_TRUNCATED"):
            fields["failure_code"] = call["failure_code"]
        calls.append(fields)
    return calls


def _stream_mode(call: _Row) -> str:
    # The frozen policy (notably auto) is not evidence of the mode actually sent.
    mode = call.get("reasoning_mode")
    return mode if mode in _STREAM_MODES else "unknown"


def _output_rate(calls: list[_Row]) -> float | None:
    speeds = [c["output_tokens_per_second"] for c in calls if "output_tokens_per_second" in c]
    return percentile(speeds, 0.50)


def _stream_metrics(streams: list[_Row]) -> dict:
    content = [s["first_content_ms"] for s in streams if "first_content_ms" in s]
    reasoning = [s for s in streams if "first_reasoning_ms" in s]
    # Pair before taking percentiles. An off-mode call need not emit reasoning.
    gaps = [
        s["first_content_ms"] - s["first_reasoning_ms"]
        for s in reasoning
        if "first_content_ms" in s and s["first_content_ms"] >= s["first_reasoning_ms"]
    ]
    connections = [s["connection_reused"] for s in streams if "connection_reused" in s]
    waits = [s["connection_wait_ms"] for s in streams if "connection_wait_ms" in s]
    return {
        "stream_n": len(streams) or None,
        "content_n": len(content) if streams else None,
        "p50_ms": percentile(content, 0.50),
        "p95_ms": percentile(content, 0.95),
        "reasoning_n": len(reasoning) if streams else None,
        "reasoning_to_content_n": len(gaps) if streams else None,
        "reasoning_to_content_p50_ms": percentile(gaps, 0.50),
        "reasoning_to_content_p95_ms": percentile(gaps, 0.95),
        "connection_n": len(connections) or None,
        "connection_reused_n": sum(connections) if connections else None,
        "connection_wait_n": len(waits) or None,
        "connection_wait_p50_ms": percentile(waits, 0.50),
        "connection_wait_p95_ms": percentile(waits, 0.95),
    }


def _label(calls: list[_Row], key: str, default: str | None) -> str | None:
    values = {call[key] for call in calls if key in call}
    if not values:
        return default
    return values.pop() if len(values) == 1 else "mixed"


def _complete_group(obs: _Row, group: list[_Row]) -> bool:
    """A final retry receipt cannot rule out issues on earlier attempts."""
    if not group or any(call.get("attempt_count") != 1 for call in group):
        return False
    billing = _mapping(_mapping(obs.get("timing")).get("billing"))
    if billing:
        attempts = billing.get("provider_attempt_count")
        if (
            billing.get("collection_complete") is not True
            or type(attempts) is not int
            or attempts != len(group)
        ):
            return False
    expected = obs.get("model_step_count", len(group))
    return type(expected) is int and expected == len(group)


def _default_override(primary: _Row, mode: str) -> bool:
    # Frozen default preserves legacy request preferences. The endpoint itself
    # is intentionally unavailable here; compare its bound signature instead.
    provider, model = primary.get("provider"), primary.get("model")
    if provider == "deepseek" and model in ("deepseek-flash", "deepseek/deepseek-flash"):
        return mode in ("off", "low")
    return (
        mode == "off"
        and provider == "openai-compatible"
        and (
            model in ("deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1214")
            or (
                model == "deepseek-v4.1-flash"
                and primary.get("aliyun_deepseek_non_thinking") is True
            )
        )
    )


def _identity(snapshot: _Row, calls: list[_Row], production: str | None, complete: bool) -> dict:
    primary = _mapping(snapshot.get("primary"))
    frozen = _gateway_fields({**primary, "gateway_signature": snapshot.get("signature")})
    signature = frozen.get("gateway_signature") if snapshot.get("comparable") is True else None
    incomplete = not complete
    mismatch = False
    for call in calls:
        if call.get("operation") == "generate":
            mismatch = True
        elif call.get("operation") != "stream":
            incomplete = True
        for key in ("gateway_signature", "gateway_adapter", "provider", "model"):
            if key not in call or key not in frozen:
                incomplete = True
            elif call[key] != frozen[key]:
                mismatch = True
        mode = call.get("reasoning_mode")
        configured = frozen.get("reasoning_mode")
        if not mode or not configured or mode == "auto":
            incomplete = True
        elif configured == "auto":
            if mode != "default" and mode not in (primary.get("reasoning_modes") or ()):
                mismatch = True
        elif mode != configured and not (
            configured == "default" and _default_override(primary, mode)
        ):
            mismatch = True
        if call.get("fallback_used") is True:
            mismatch = True
    parity = "unknown"
    if signature and isinstance(production, str) and re.fullmatch("[a-f0-9]{64}", production):
        if mismatch or signature != production:
            parity = "mismatch"
        elif not incomplete:
            parity = "match"
    return {
        "model": _label(calls, "model", frozen.get("model")),
        "adapter": _label(calls, "gateway_adapter", frozen.get("gateway_adapter")),
        "mode": _label(calls, "reasoning_mode", frozen.get("reasoning_mode")),
        "signature": signature,
        "parity": parity,
    }


def _grade(observation: _Row) -> bool | None:
    """Restrict the offline fallback to deterministic answer scorers.

    A structured predicate can just check that execution succeeded. Human
    and semantic verdicts require the verified receipt map in gateway_report.
    """
    score = _mapping(observation.get("scoring"))
    outcomes = [
        item.get("status")
        for item in _records(score.get("scorers"))
        if item.get("type") in _ANSWER_SCORERS and item.get("role") in ("REQUIRED", "QUALITY")
    ]
    if outcomes and all(status in ("PASS", "FAIL") for status in outcomes):
        return all(status == "PASS" for status in outcomes)
    return None


def _executions(obs: _Row) -> list[_Row]:
    # This is an all-records predicate, not an action counter. The same event
    # may occur in several projections. A conflicting receipt must veto success.
    executions = [
        call
        for key in ("executed_calls", "tool_execute_calls", "action_calls")
        for call in _records(obs.get(key))
    ]
    approvals = _records(obs.get("approval_facts"))
    for event in _records(obs.get("execution_evidence")):
        if event.get("kind") in ("TOOL_EXECUTE", "ACTION"):
            executions.append(event)
        elif event.get("kind") == "APPROVAL":
            approvals.append(event)
    # A decision is not a dispatch. An approval's execution status may be
    # the only durable receipt after an interrupted external action.
    executions.extend(
        fact for fact in approvals if fact.get("execution_status") not in (None, "NOT_STARTED")
    )
    return executions


def _execution_success(executions: list[_Row]) -> bool | None:
    if not executions:
        return None
    incomplete = False
    for call in executions:
        if call.get("error_code") or call.get("failure_code"):
            return False
        statuses = [call[k] for k in ("execution_status", "status") if k in call]
        if not statuses or None in statuses:
            incomplete = True
        if any(
            status is not None and status not in ("SUCCESS", "SUCCEEDED", "COMPLETED", "OK")
            for status in statuses
        ):
            return False
    return None if incomplete else True


def _tools(observations: list[_Row]) -> dict:
    args, successes = [], []
    for obs in observations:
        executed = _executions(obs)
        if obs.get("category") != "TOOL" and not executed and not obs.get("expected_tool_count"):
            continue
        score = _mapping(obs.get("scoring"))
        expected = score.get("expected_arguments_hash")
        identity = score.get("expected_tool_identity")
        matched = None
        if (
            isinstance(identity, str)
            and identity
            and isinstance(expected, str)
            and re.fullmatch("[a-f0-9]{64}", expected)
        ):
            hashes = [
                call.get("arguments_hash")
                for call in executed
                if (call.get("identity") or call.get("tool_identity")) == identity
            ]
            if expected in hashes:
                matched = True
            elif executed and all(hashes):
                matched = False
        args.append(matched)
        succeeded = _execution_success(executed)
        successes.append(False if matched is False else succeeded)
    return {
        "tool_cases": len(args) if args or any(o.get("category") for o in observations) else None,
        "tool_args_ok": sum(args) if args and None not in args else None,
        "tool_success": sum(successes) if successes and None not in successes else None,
    }


def _usage_complete(obs: _Row, calls: list[_Row]) -> bool:
    """A missing gateway estimate is allowed when frozen prices cover all usage."""
    billing = _mapping(_mapping(obs.get("timing")).get("billing"))
    if obs.get("model_attempts") and obs.get("model_attempt_collection_complete") is not True:
        return False
    if calls and not _complete_group(obs, calls):
        return False
    if any(
        "total_tokens" in call
        and "input_tokens" in call
        and "output_tokens" in call
        and call["total_tokens"] != call["input_tokens"] + call["output_tokens"]
        for call in calls
    ):
        return False
    return not billing or (
        bool(calls)
        and type(billing.get("known_usage_count")) is int
        and billing["known_usage_count"] == len(calls)
    )


def _usage(case: EvaluationExperimentCaseResult, calls: list[_Row]) -> tuple | None:
    """Do not price a final response as though it covered invisible retry attempts."""
    obs = _mapping(case.observation)
    billing = _mapping(_mapping(obs.get("timing")).get("billing"))
    keys = ("input_tokens", "output_tokens", "cached_tokens")
    if calls and billing and all(all(key in call for key in keys) for call in calls):
        return tuple(sum(call[key] for call in calls) for key in keys)
    if obs.get("aggregate_billing_complete") is True and not _has_extra_charges(obs):
        values = (case.input_tokens, case.output_tokens, case.cached_tokens)
        if all(type(n) is int and n >= 0 for n in values) and values[2] <= values[0]:
            return values
    return None


def _has_extra_charges(obs: _Row) -> bool:
    return any(
        obs.get(key)
        for key in (
            "judge_attempts",
            "answer_quality_judgement",
            "interactive_layer2",
            "interactive_simulator",
        )
    )


def _judge_total(obs: _Row, currency: str) -> Decimal | None:
    receipts = obs.get("judge_attempts", [])
    if not isinstance(receipts, list) or (obs.get("answer_quality_judgement") and not receipts):
        return None
    extra = Decimal(0)
    for receipt in _records(receipts):
        if receipt.get("status") != "PRICED" or receipt.get("cost_currency") != currency:
            return None
        try:
            amount = Decimal(str(receipt.get("cost_amount")))
        except InvalidOperation:
            return None
        if not amount.is_finite() or amount < 0 or amount.adjusted() > 20:
            return None
        extra += amount
    return extra


def _case_amount(case, currency, quote):
    """Runner KNOWN is the combined frozen settlement, including auxiliary models."""
    obs = _mapping(case.observation)
    missing = obs.get("recovery_missing_fields") or ()
    if not isinstance(missing, (list, tuple)) or "judge_billing" in missing:
        return None
    if "aggregate_billing_complete" in obs and obs["aggregate_billing_complete"] is not True:
        return None
    if "cost_status" in obs or _has_extra_charges(obs):
        amount = case.cost_amount
        if (
            obs.get("cost_status") != "KNOWN"
            or case.cost_currency != currency
            or not isinstance(amount, Decimal)
            or not amount.is_finite()
            or amount < 0
        ):
            return None
        judge = _judge_total(obs, currency)
        if judge is None or amount < judge:
            return None
        if judge and quote is not None and amount < quote + judge:
            return None
        return amount
    # No persisted settlement: only reprice complete, agent-only observations.
    return quote


def _billing(cases, groups, pricing, snapshot):
    primary = _mapping(snapshot.get("primary"))
    currency = _gateway_fields({"currency": pricing.currency}).get("currency") if pricing else None
    amounts, usage = [], []
    savings = Decimal(0)
    can_save = bool(currency) and pricing.cached_input_price_per_1m is not None
    for case, group in zip(cases, groups, strict=True):
        if not _usage_complete(_mapping(case.observation), group):
            return dict.fromkeys(("cache_ratio", "cost_per_case", "cache_savings", "currency"))
        counts = _usage(case, group)
        quote = None
        if counts is not None:
            usage.append(counts)
            if currency and all(
                call.get("provider", primary.get("provider")) == pricing.provider
                and call.get("model", primary.get("model")) == pricing.model
                and not call.get("fallback_used")
                for call in (group or [{}])
            ):
                quote = price_aggregate_usage(
                    pricing,
                    input_tokens=counts[0],
                    output_tokens=counts[1],
                    cached_tokens=counts[2],
                ).amount
                if quote is not None and (not quote.is_finite() or quote < 0):
                    quote = None
        if quote is None:
            can_save = False
        elif can_save:
            discount = pricing.input_price_per_1m - pricing.cached_input_price_per_1m
            savings += Decimal(counts[2]) * discount / 1_000_000
        if currency:
            amounts.append(_case_amount(case, currency, quote))

    inputs = sum(row[0] for row in usage)
    ratio = sum(row[2] for row in usage) / inputs if inputs and len(usage) == len(cases) else None
    cost = sum(amounts) / len(cases) if amounts and None not in amounts else None
    return {
        "cache_ratio": ratio,
        "cost_per_case": cost,
        "cache_savings": savings if cost is not None and can_save else None,
        "currency": currency if cost is not None else None,
    }


def summarize(
    cases: Sequence[EvaluationExperimentCaseResult],
    *,
    snapshot: _Row,
    pricing: PricingSnapshot | None,
    production_signature: str | None,
    verified_grades: Mapping[UUID, bool] | None = None,
) -> dict[str, Any]:
    """Count each trial once, but measure first content per logical gateway call."""
    observations = [_mapping(case.observation) for case in cases]
    groups = [_calls(obs) for obs in observations]
    calls = [call for group in groups for call in group]
    streams = [call for call in calls if call.get("operation") == "stream"]
    buckets: dict[str, list[_Row]] = {mode: [] for mode in _STREAM_MODES}
    for stream in streams:
        buckets[_stream_mode(stream)].append(stream)
    grades: list[bool] = []
    mode_grades: dict[str, list[bool]] = {mode: [] for mode in _STREAM_MODES}
    failures = timeouts = protocols = 0
    causes_known = bool(cases)
    terminal = False
    complete = bool(cases)
    truncated = 0
    all_limits_known = bool(cases)
    for case, obs, group in zip(cases, observations, groups, strict=True):
        terminal_codes = [
            case.failure_code,
            case.observed_agent_failure_code,
            obs.get("observed_agent_failure_code"),
            obs.get("failure_code"),
        ]
        codes = terminal_codes.copy()
        codes.extend(call.get("failure_code") for call in group)
        codes.extend(step.get("error_code") for step in _records(obs.get("trajectory_steps")))
        # Runner success means observation collection succeeded. The agent
        # itself can have failed even when the case row is SUCCEEDED.
        terminal |= case.status in ("SUCCEEDED", "FAILED", "CANCELLED")
        agent_status = case.observed_agent_status or obs.get("observed_agent_status")
        failures += (
            case.status in ("FAILED", "CANCELLED")
            or agent_status in ("FAILED", "CANCELLED", "NEEDS_ATTENTION", "TIMED_OUT")
            or any(terminal_codes)
            or any(call.get("status") in ("error", "failed", "cancelled") for call in group)
        )
        transport = {call["transport_failure"] for call in group if "transport_failure" in call}
        timeouts += "timeout" in transport or any(
            code in ("MODEL_TIMEOUT", "TIMEOUT", "CASE_TIMEOUT", "EVALUATION_CASE_TIMEOUT")
            for code in codes
        )
        protocols += "protocol" in transport or "MODEL_BAD_RESPONSE" in codes
        measured = _complete_group(obs, group)
        complete &= measured
        # Unknown settlement and stream interruption alone do not identify a cause.
        ambiguous = ("UNKNOWN_OUTCOME", "MODEL_STREAM_INTERRUPTED")
        if (
            not measured
            or (not transport and any(code in ambiguous for code in codes))
            or any(
                not call.get("transport_failure")
                and (
                    call.get("failure_code") in ambiguous
                    or (call.get("status") != "ok" and not call.get("failure_code"))
                )
                for call in group
            )
        ):
            causes_known = False
        # A report passes a verified map, including when it is empty. Never fill
        # gaps in that map from self-reported case scores.
        grade = _grade(obs) if verified_grades is None else verified_grades.get(case.id)
        if grade is not None:
            grades.append(grade)
            if verified_grades is not None and measured:
                mode = _stream_mode(group[0])
                if mode != "unknown" and all(
                    c.get("operation") == "stream" and _stream_mode(c) == mode for c in group
                ):
                    mode_grades[mode].append(grade)
        flags = [call.get("output_limit_reached") for call in group]
        if "MODEL_OUTPUT_TRUNCATED" in codes or any(flag is True for flag in flags):
            truncated += 1
        elif not measured or not all(flag is False for flag in flags):
            all_limits_known = False
    return {
        **_identity(snapshot, calls, production_signature, complete),
        "cases": len(cases),
        "failures": failures if terminal else None,
        "timeouts": timeouts if terminal and (timeouts or causes_known) else None,
        "truncated": truncated if truncated or all_limits_known else None,
        "protocol_errors": protocols if terminal and (protocols or causes_known) else None,
        **_stream_metrics(streams),
        "by_mode": [
            {
                "mode": mode,
                **_stream_metrics(bucket),
                "tokens_per_second": _output_rate(bucket),
                "graded": len(mode_grades[mode]) or None,
                "correct": sum(mode_grades[mode]) if mode_grades[mode] else None,
            }
            for mode, bucket in buckets.items()
            if bucket
        ],
        "tokens_per_second": _output_rate(calls),
        "graded": len(grades) if grades else None,
        "correct": sum(grades) if grades else None,
        **_billing(cases, groups, pricing, snapshot),
        **_tools(observations),
    }
