"""Voice v1. Evaluate sealed, content-free receipts independently of a speech vendor."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from packages.evaluation.metrics import MetricStatus, MetricValue, _not_available, percentile

VERSION = "voice-v1"
KEY = "voice_v1"
_TIMES = ("first_sound_ms", "server_audio_ms", "local_silence_ms", "mute_ack_ms")
_GRADES = ("spoken_pass", "draft_pass", "expert_called", "script_matched", "late_audio_blocked")
_FIELDS = frozenset(
    (*_TIMES, *_GRADES, "pcm_sha256", "completed", "intent", "behavior", "estimated_cny")
)
_INTENTS = ("tech", "control", "social")


def _number(value: Any) -> bool:
    return type(value) in (float, int) and 0 <= value < 1e12 and math.isfinite(value)


def expert_handoff_ms(metrics: Mapping[str, Any]) -> float | None:
    """First server audio delivery to first expert audio delivery on one completed turn.

    Both marks use the same commit clock. The span includes the introduction,
    so it cannot measure silence or client playout. Only the online ledger has
    both marks and the introduction flag. Keep sealed voice_v1 receipts closed.
    """
    start = metrics.get("server_audio_ms")
    stop = metrics.get("expert_audio_ms")
    if metrics.get("introduction") is not True:
        return None
    if not (_number(start) and _number(stop) and start <= stop <= 120000):
        return None
    return round(stop - start, 3)


def _valid(target: Mapping[str, Any], v: Any) -> bool:
    return (
        type(v) is dict
        and not (v.keys() - _FIELDS)
        and type(v.get("completed")) is bool
        and type(v.get("pcm_sha256")) is str
        and re.fullmatch("[a-f0-9]{64}", v["pcm_sha256"]) is not None
        and v["pcm_sha256"] == target.get("pcm_sha256")
        and all(v.get(k) is None or type(v[k]) is bool for k in _GRADES)
        and all(v.get(k) is None or _number(v[k]) for k in (*_TIMES, "estimated_cny"))
        and all(v.get(k) in (*_INTENTS, "other", None) for k in ("intent", "behavior"))
    )


def _delivery_allowed(case: Any, obs: Mapping[str, Any]) -> bool:
    # A successful evaluation job can still have observed a failed agent.
    statuses = (
        getattr(case, "observed_agent_status", None),
        obs.get("observed_agent_status"),
        obs.get("status"),
    )
    codes = (
        getattr(case, "failure_code", None),
        getattr(case, "observed_agent_failure_code", None),
        obs.get("observed_agent_failure_code"),
        obs.get("failure_code"),
    )
    return (
        getattr(case, "status", "SUCCEEDED") == "SUCCEEDED"
        and all(status in (None, "SUCCEEDED") for status in statuses)
        and all(code in (None, "", "OK") for code in codes)
    )


def _receipts(rows: Sequence[tuple[Any, Any, Any]]) -> list[tuple[str, dict]]:
    # A join may repeat a case. Never deduplicate by sound: distinct trials
    # and the original ID-less lab rows can legitimately share the same PCM.
    eligible: list[tuple[str, dict]] = []
    seen = {}
    for case, item, variant in rows:
        expected = getattr(item, "expected", None)
        target = expected.get(KEY) if isinstance(expected, Mapping) else None
        if not isinstance(target, Mapping) or target.get("intent") not in (*_INTENTS, "interrupt"):
            continue
        intent = target["intent"]
        obs = getattr(case, "observation", None)
        obs = obs if isinstance(obs, Mapping) else {}
        value = obs.get(KEY)
        receipt = value if _valid(target, value) else {}
        allowed = _delivery_allowed(case, obs)
        case_id = getattr(case, "id", None)
        if case_id is not None:
            evidence = (
                getattr(item, "id", None),
                getattr(variant, "id", None),
                getattr(case, "agent_run_id", None),
                intent,
                target.get("pcm_sha256"),
                allowed,
                receipt,
            )
            key = str(case_id)
            if key in seen:
                index, original = seen[key]
                if evidence != original:
                    # Quarantine permanently, even if the first copy reappears.
                    prior = eligible[index][0]
                    eligible[index] = (prior if prior == intent else "unknown", {})
                continue
            seen[key] = (len(eligible), evidence)
        if receipt and not allowed:
            # Keep independent dispatch and price evidence, never credit delivery.
            receipt = {**receipt, "completed": False}
        eligible.append((intent, receipt))
    return eligible


def voice_metrics(rows: Sequence[tuple[Any, Any, Any]]) -> dict[str, MetricValue]:
    """Join labels from the frozen item, never from model-generated metadata.

    Failed and unverified deliveries remain in expected-task denominators.
    Unobserved routing/latency is unavailable rather than a fabricated zero.
    No free-form text or subject identifier can reach a metric snapshot here.
    """
    eligible = _receipts(rows)
    if not eligible:
        return {}
    answers = [(k, v) for k, v in eligible if k != "interrupt"]
    barge = [v for k, v in eligible if k == "interrupt"]
    tech = [v for k, v in answers if k == "tech"]
    simple = [v for k, v in answers if k in ("control", "social")]
    verified = [v for _, v in eligible if v]
    drafts = [v for v in tech if v.get("draft_pass") is not None]
    result = {}

    def rate(name, values, *, total=None):
        name = "voice_" + name
        n = len(values)
        denom = n if total is None else total
        if not n or not denom:
            result[name] = _not_available(name, "no_eligible_voice_evidence", version=VERSION)
            return
        passed = sum(x is True for x in values)
        result[name] = MetricValue(
            name,
            MetricStatus.AVAILABLE,
            passed / denom,
            n,
            passed,
            denom,
            evaluator_version=VERSION,
            details={"unobserved": denom - n},
        )

    rate("receipt_coverage", [bool(v) for _, v in eligible])
    rate("completion_rate", [v.get("completed") for _, v in answers])
    rate(
        "intent_accuracy",
        [k == v["intent"] for k, v in answers if v.get("intent")],
        total=len(answers),
    )
    rate(
        "behavior_accuracy",
        [k == v["behavior"] and v["completed"] for k, v in answers if v.get("behavior")],
        total=len(answers),
    )
    rate("technical_pass_rate", [v.get("completed") and v.get("spoken_pass") for v in tech])
    rate("simple_pass_rate", [v.get("completed") and v.get("spoken_pass") for v in simple])
    rate(
        "technical_dispatch_rate",
        [v["expert_called"] for v in tech if v.get("expert_called") is not None],
        total=len(tech),
    )
    rate(
        "simple_bypass_rate",
        [not v["expert_called"] for v in simple if v.get("expert_called") is not None],
        total=len(simple),
    )
    rate("technical_draft_pass_rate", [v["draft_pass"] for v in drafts])
    rate(
        "script_match_rate",
        [v["script_matched"] for v in drafts if v.get("script_matched") is not None],
        total=len(drafts),
    )
    rate(
        "correct_draft_retention",
        [v["completed"] and v.get("spoken_pass") for v in drafts if v["draft_pass"]],
    )
    rate(
        "late_audio_blocked_rate",
        [
            v["completed"] and v["late_audio_blocked"]
            for v in barge
            if v.get("late_audio_blocked") is not None
        ],
        total=len(barge),
    )
    for key in _TIMES:
        source = barge if key in ("local_silence_ms", "mute_ack_ms") else [v for _, v in answers]
        times = [v[key] for v in source if v.get(key) is not None and v["completed"]]
        for rank in (50, 95):
            name = f"voice_{key[:-3]}_p{rank}_ms"
            result[name] = (
                MetricValue(
                    name,
                    MetricStatus.AVAILABLE,
                    percentile(times, rank / 100),
                    len(times),
                    evaluator_version=VERSION,
                    details={"eligible": len(source)},
                )
                if times
                else _not_available(name, "voice_timing_missing", version=VERSION)
            )
    costs = [v["estimated_cny"] for v in verified if v.get("estimated_cny") is not None]
    name = "voice_mean_estimated_cny"
    result[name] = (
        MetricValue(
            name,
            MetricStatus.AVAILABLE,
            math.fsum(costs) / len(costs),
            len(costs),
            evaluator_version=VERSION,
            details={"currency": "CNY", "invoice": False},
        )
        if len(costs) == len(eligible)
        else _not_available(name, "incomplete_voice_pricing", version=VERSION)
    )
    return result
