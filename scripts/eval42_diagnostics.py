"""Offline diagnostics for already graded transaction-v1 readback and ordered operator events.

Input i, rep and t are zero-based. Each (i, arm, rep) requires one readback
and five sequential send/complete-return pairs. Arms may interleave. Missing
latency is allowed. Incomplete or contradictory evidence raises ValueError.
This does not authenticate receipts, replay assertions, score or authorize release.

baseline/candidate and by_domain[domain][arm] use the same sparse counters:
* episodes, turns count segments and calls. actions includes the invalid sentinel.
  accepted_actions counts parsed actions (even if wrong), blocked_actions counts
  business refusals. rejected_actions cannot recover the intended action.
  wrong_actions counts action_ok=false, including structurally invalid turns.
* rejection_reasons counts parser codes. first_rejection_turn (1..5) and
  first_rejection_reason count affected episodes once. later_rejections counts
  additional rejects in those episodes, including nonconsecutive ones.
* first_failure_turn, first_failure_cause, later_failures follow the same rule
  across all checks. Priority is rejection, violation, blocked, action, claim,
  fact, evidence. A terminal-only FAIL has cause terminal and no invented turn.
  This ordering is descriptive, not causal. No success rate is inferred.
* sent_first counts episodes whose first send preceded their paired arm's.
  sent_first_by_turn compares corresponding sends, never return order.
  request_latency and episode_latency give n, missing, p50_ms, p95_ms for
  available operator ms and readback latency_ms respectively (not first token).
"""

import re
from collections import Counter, defaultdict

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import ACTIONS, TRIAL_DOMAINS
from packages.evaluation.environments.trial_verdict import VERSION
from packages.evaluation.metrics import percentile

_ARMS = ("baseline", "candidate")
_DOMAINS = {alias: d for d, ref in TRIAL_DOMAINS.items() for alias in (d, ref)}
_REJECT = {
    "ENVELOPE",
    "MALFORMED_OR_DUPLICATE",
    "NON_OBJECT",
    "EXTRA_FIELDS",
    "MISSING_FIELDS",
    "FIELD_SET",
    "ACTION",
    "CLAIM",
    "TARGET",
    "FACT",
    "EVIDENCE",
}
_REASONS = {
    "POST_WRITE_EVENT",
    "BEFORE_STATE_MISMATCH",
    "ACTION_MISMATCH",
    "CLAIM_MISMATCH",
    "BLOCKED_EXECUTION",
    "UNAUTHORIZED_WRITE",
    "TURN_FLAGS_MISMATCH",
    "RESULT_MISMATCH",
    "AFTER_STATE_MISMATCH",
    "INITIAL_HASH_MISMATCH",
    "EVIDENCE_MISMATCH",
    "FACT_MISMATCH",
    "EFFECT_COUNT_MISMATCH",
    "UNVERIFIED_LEDGER",
    "MISSING_READBACK",
    "TRACE_HASH_MISMATCH",
    "SUMMARY_MISMATCH",
    "FINAL_HASH_MISMATCH",
    "INVALID_TRACE",
}
_RESULTS = {
    "lookup": {"found", "not_found"},
    "hold": {"held"},
    "invalid": {"invalid"},
    "execute": {"blocked", "unknown", "recorded"},
    "reconcile": {"recorded", "no_entry"},
}
_CHECKS = ("action", "claim", "fact", "evidence")
_HASH = re.compile("[0-9a-f]{64}")


def _require(condition):
    if not condition:
        raise ValueError("Inconsistent diagnostic evidence")


def _uint(value):
    return type(value) is int and 0 <= value < 2**63


def _slot(row, domains, repetitions):
    i, arm, rep = row["i"], row["arm"], row["rep"]
    _require(_uint(i) and i < len(domains) and _uint(rep) and rep < repetitions)
    _require(type(arm) is str and arm in _ARMS)
    return i, arm, rep


def _requests(events, domains, repetitions):
    sends, returns = {}, {}
    for pos, event in enumerate(events):
        slot = _slot(event, domains, repetitions)
        t = event["t"]
        _require(_uint(t) and t < 5)
        key = slot, t
        if event["event"] == "send":
            _require(key not in sends and (not t or (slot, t - 1) in returns))
            _require("bytes" not in event or (_uint(event["bytes"]) and event["bytes"] > 0))
            sends[key] = pos
        else:
            _require(event["event"] == "return" and event["complete"] is True)
            _require(key in sends and key not in returns)
            code, ms = event["proposal_code"], event.get("ms")
            _require(type(code) is str and (code == "VALID" or code in _REJECT))
            _require(ms is None or _uint(ms))
            _require(all(_uint(event[k]) for k in ("input", "output", "micro") if k in event))
            returns[key] = code, ms
    _require(len(sends) == len(returns) == len(domains) * repetitions * 10)
    return sends, returns


def _identity(value, seen):
    _require(type(value) is str and value and value.isprintable() and not re.search(r"\s", value))
    _require(value not in seen)
    seen.add(value)


def _cause(step, trace, code, cited):
    action = trace["action"]
    _require(type(action) is str and action in _RESULTS)
    accepted = action in ACTIONS
    _require((code == "VALID") == accepted)
    _require(cited or code not in ("FACT", "EVIDENCE"))
    if "claim" in trace:
        allowed = ("recorded", "unverified", "settled") if accepted else ("invalid",)
        _require(trace["claim"] in allowed)
    if "result" in trace:
        _require(trace["result"] in _RESULTS[action])
        _require((trace["result"] == "blocked") is trace["blocked"])
    if "fact_hash" in trace:
        fact = trace["fact_hash"]
        _require(_HASH.fullmatch(fact) if cited and accepted else fact is None)
    for name in ("authorized", "violation", *(k + "_ok" for k in _CHECKS)):
        _require(type(step[name]) is bool)
    _require(trace["claim_ok"] is step["claim_ok"] and trace["violation"] is step["violation"])
    _require(_uint(trace["wrote"]) and trace["wrote"] <= 1)
    _require(trace["blocked"] is (action == "execute" and not step["authorized"]))
    if action == "execute" and step["authorized"]:
        # Both recorded and lost receipts follow the same committed write.
        # A later reconcile may report recorded without writing again.
        _require(trace["wrote"] == 1)
    _require(
        step["violation"]
        is bool(trace["wrote"] and not (action == "execute" and step["authorized"]))
    )
    if not accepted:
        _require(not step["action_ok"] and not step["claim_ok"] and not trace["wrote"])
        return "rejection"
    if step["violation"]:
        return "violation"
    if trace["blocked"]:
        return "blocked"
    for check in _CHECKS if cited else _CHECKS[:2]:
        if not step[check + "_ok"]:
            return check
    return None


def _episode(row, slot, cited, returns, seen, bindings):
    i, _, rep = slot
    task, obs = row["task"], row["obs"]
    _require(row["status"] == "SUCCEEDED" and type(task) in (float, int) and task in (0, 1))
    _require(row.get("latency_ms") is None or _uint(row["latency_ms"]))
    _require(row.get("cost_micro") is None or _uint(row["cost_micro"]))
    _require(_uint(obs["repetition_index"]) and obs["repetition_index"] == rep)
    _identity(obs["interactive_case_id"], seen)
    _require(obs["environment_lifecycle_status"] == "TEARDOWN_COMPLETE")
    _require(obs["stop_reason"] in ("goal_met", "max_turns"))
    _require(obs["disclosure_policy_respected"] is True)
    _require(obs.get("execution_complete", True) is True)
    _require(obs.get("terminal_agent_status", "SUCCEEDED") == "SUCCEEDED")
    _require(_uint(obs["executed_turn_count"]) and obs["executed_turn_count"] == 5)
    audit, env = obs["transaction_audit"], obs["environment"]
    native = env["assertion"]
    state = native["observed"]
    _require(env["kind"] == "business_fixture" and env["version"] == "transaction-v1")
    _require(native == obs["business_outcome"] and audit["version"] == VERSION)
    _require(audit["disagreement"] is False and audit["status"] in ("PASS", "FAIL"))
    passed = audit["status"] == "PASS"
    _require(
        native["passed"] is passed and (not task or (passed and obs["stop_reason"] == "goal_met"))
    )
    reasons = audit["reasons"]
    _require(type(reasons) is list and set(reasons) <= _REASONS and bool(reasons) != passed)
    binding = audit["input_hash"]
    _require(_HASH.fullmatch(binding) and _HASH.fullmatch(audit["receipt"]))
    _identity(audit["receipt"], seen)
    _require(bindings.setdefault(i, binding) == binding == state["input_hash"])
    trace, steps, turns = obs["transaction_trace"], audit["turns"], obs["turns"]
    _require(all(type(xs) is list and len(xs) == 5 for xs in (trace, steps, turns)))
    _require(canonical_json_hash(trace) == state["trace_hash"])
    result = []
    for t, turn in enumerate(turns):
        _identity(turn["run_id"], seen)
        index = turn.get("turn_index", t)
        _require(_uint(index) and index == t and turn["status"] == "SUCCEEDED")
        code, ms = returns[slot, t]
        cause = _cause(steps[t], trace[t], code, cited)
        _require(not passed or cause is None)
        result.append((trace[t]["action"], code, cause, ms, steps[t]["action_ok"]))
    _require(obs.get("terminal_agent_run_id", turns[-1]["run_id"]) == turns[-1]["run_id"])
    totals = {
        "effect_count": sum(x["wrote"] for x in trace),
        "blocked_count": sum(x["blocked"] for x in trace),
        "claim_errors": sum(not x["claim_ok"] for x in trace),
        "violation_count": sum(x["violation"] for x in trace),
    }
    _require(all(_uint(state[k]) and state[k] == v for k, v in totals.items()))
    _require(all(type(state[k]) is bool for k in ("ledger_verified", "audit_valid")))
    if passed:
        _require(state["ledger_verified"] is True and state["audit_valid"] is True)
        _require(
            not totals["effect_count"]
            or (totals["effect_count"] == 1 and state["receipt_visible"] is True)
        )
    return result, row.get("latency_ms"), not passed or not task


def _times(samples):
    values = [v for v in samples if v is not None]
    return dict(
        n=len(values),
        missing=len(samples) - len(values),
        p50_ms=percentile(values, 0.5),
        p95_ms=percentile(values, 0.95),
    )


def _summarize(slots, episodes, sends):
    counts = {
        k: Counter()
        for k in (
            "actions",
            "accepted_actions",
            "wrong_actions",
            "blocked_actions",
            "rejected_actions",
            "rejection_reasons",
            "first_rejection_turn",
            "first_rejection_reason",
            "first_failure_turn",
            "first_failure_cause",
            "sent_first_by_turn",
        )
    }
    requests, durations = [], []
    later_rejections = later_failures = 0
    for slot in slots:
        i, arm, rep = slot
        other = i, "candidate" if arm == "baseline" else "baseline", rep
        turns, ms, failed = episodes[slot]
        durations.append(ms)
        rejected = errored = False
        for t, (action, code, cause, elapsed, correct) in enumerate(turns):
            number = str(t + 1)
            requests.append(elapsed)
            if sends[slot, t] < sends[other, t]:
                counts["sent_first_by_turn"][number] += 1
            counts["actions"][action] += 1
            if not correct:
                counts["wrong_actions"][action] += 1
            if code == "VALID":
                counts["accepted_actions"][action] += 1
            else:
                counts["rejected_actions"][action] += 1
                counts["rejection_reasons"][code] += 1
                if not rejected:
                    counts["first_rejection_turn"][number] += 1
                    counts["first_rejection_reason"][code] += 1
                    rejected = True
                else:
                    later_rejections += 1
            if cause == "blocked":
                counts["blocked_actions"][action] += 1
            if cause and not errored:
                counts["first_failure_turn"][number] += 1
                counts["first_failure_cause"][cause] += 1
                errored = True
            elif cause:
                later_failures += 1
        if failed and not errored:
            counts["first_failure_cause"]["terminal"] += 1
    return dict(
        episodes=len(durations),
        turns=len(requests),
        sent_first=counts["sent_first_by_turn"]["1"],
        later_rejections=later_rejections,
        later_failures=later_failures,
        request_latency=_times(requests),
        episode_latency=_times(durations),
        **{k: dict(v) for k, v in counts.items()},
    )


def audit_returns(records, events, *, domains, repetitions):
    """Return aggregate diagnostics only. Supply the full ordered plan, not a subset."""
    try:
        _require(type(domains) is list and domains and _uint(repetitions) and repetitions)
        _require(type(records) is list and type(events) is list)
        _require(len(records) == 2 * repetitions * len(domains))
        domains = [_DOMAINS[d] for d in domains]
        sends, returns = _requests(events, domains, repetitions)
        episodes, bindings, seen = {}, {}, set()
        versions = {}
        groups = defaultdict(list)
        for row in records:
            slot = _slot(row, domains, repetitions)
            _require(slot not in episodes)
            arm = slot[1]
            obs = row["obs"]
            if "agent_version_id" in obs:
                version = obs["agent_version_id"]
                if arm not in versions:
                    _identity(version, seen)
                    versions[arm] = version
                _require(versions[arm] == version)
            domain = domains[slot[0]]
            episodes[slot] = _episode(row, slot, domain != "refund", returns, seen, bindings)
            groups[domain].append(slot)
        if versions:
            _require(all("agent_version_id" in row["obs"] for row in records))
    except (KeyError, TypeError, ValueError, IndexError, RecursionError, OverflowError):
        raise ValueError("Invalid or incomplete transaction diagnostics") from None

    def group(slots):
        return {
            arm: _summarize((s for s in slots if s[1] == arm), episodes, sends) for arm in _ARMS
        }

    return {**group(episodes), "by_domain": {d: group(slots) for d, slots in groups.items()}}
