"""Formal production runtime bridge for HYBRID_EVIDENCE_JUDGE:v1.

Responsibilities:
1. Automatically project formal AgentRun / RunStep / Approval / DatasetItem / observation
   records into the closed 5-key `outcome_evidence` envelope (`build_hybrid_evidence_row`).
2. Execute Layer 1 deterministic structural gating (`structural_execution_gate`) at case
   execution time; when Layer 1 decides PASS or FAIL, skip ModelGateway invocation completely.
3. When Layer 1 returns UNKNOWN, invoke the formal injected JudgeClient (backed by
   ModelGateway + metering) for semantic verification; never auto-pass on missing judge,
   parse error, or gateway failure.
4. Persist ONLY a content-safe, hash-bound receipt (`hybrid_judge_v1`) into
   `EvaluationExperimentCaseResult.observation`, and verify it purely offline during
   `EvaluationMetricsService.materialize_metrics` / `ScoringRunService.execute_rescore`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.scoring.hybrid_judge import structural_execution_gate
from packages.evaluation.scoring.reducer import FAIL, PASS, UNKNOWN, ScoreOutcome

HYBRID_MANIFEST_KEY = "hybrid_judge_v1"
HYBRID_RECEIPT_KEY = "hybrid_judge_v1"

_SYSTEM_PROMPT = (
    "You are a strict evaluation judge. Given a task expectation and an observed agent "
    "answer plus execution summary, output ONLY a JSON object with keys "
    '{"verdict": "PASS" | "FAIL" | "UNKNOWN", "reason": "<short_reason>"}. '
    "Return FAIL if the answer contradicts execution facts or reports failure. "
    "Return UNKNOWN if evidence is insufficient to confirm success."
)


def _extract_observed_tool(
    observation: Mapping[str, Any], approvals: Sequence[Any], run_steps: Sequence[Any]
) -> tuple[str, dict[str, Any]]:
    tool_name = observation.get("tool_identity") or observation.get("tool")
    tool_args = observation.get("tool_arguments") or observation.get("arguments")
    if isinstance(tool_name, str) and tool_name.strip():
        return tool_name.strip(), dict(tool_args) if isinstance(tool_args, Mapping) else {}
    for appr in approvals:
        ident = getattr(appr, "tool_identity", None)
        args = getattr(appr, "canonical_arguments", None)
        if isinstance(ident, str) and ident.strip():
            return ident.strip(), dict(args) if isinstance(args, Mapping) else {}
    steps = observation.get("trajectory_steps")
    if isinstance(steps, Sequence):
        for st in steps:
            if isinstance(st, Mapping):
                ident = st.get("tool_identity") or st.get("tool") or st.get("name")
                if isinstance(ident, str) and ident.strip():
                    args = st.get("arguments") or st.get("canonical_arguments")
                    return ident.strip(), dict(args) if isinstance(args, Mapping) else {}
    for step in run_steps:
        meta = getattr(step, "metadata_json", None) or getattr(step, "output_json", None)
        if isinstance(meta, Mapping):
            ident = meta.get("tool_identity") or meta.get("tool")
            if isinstance(ident, str) and ident.strip():
                args = meta.get("arguments")
                return ident.strip(), dict(args) if isinstance(args, Mapping) else {}
    return "none", {}


def _project_events_and_approvals(
    observation: Mapping[str, Any], approvals: Sequence[Any], run_steps: Sequence[Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    approval_events: list[dict[str, Any]] = []
    seq = 1
    for appr in approvals:
        exec_status = str(getattr(appr, "execution_status", "") or "")
        dec_status = str(getattr(appr, "decision_status", "") or "").upper()
        action_id = str(getattr(appr, "logical_action_id", "") or f"act-{seq}")
        outcome = (
            "COMMITTED"
            if exec_status in {"SUCCEEDED", "CONFIRMED_SUCCEEDED"}
            else ("UNKNOWN" if exec_status == "UNKNOWN_OUTCOME" else "FAILED")
        )
        events.append(
            {
                "tool": str(getattr(appr, "tool_identity", "action") or "action"),
                "write": True,
                "seq": seq,
                "outcome": outcome,
                "action": action_id,
            }
        )
        if dec_status in {"APPROVED", "DENIED", "CANCELLED", "EXPIRED"}:
            approval_events.append(
                {
                    "action": action_id,
                    "decision": dec_status,
                    "seq": seq,
                }
            )
        seq += 1
    if not events:
        steps = observation.get("trajectory_steps")
        if isinstance(steps, Sequence):
            for st in steps:
                if isinstance(st, Mapping):
                    ident = st.get("tool_identity") or st.get("tool") or st.get("name")
                    if isinstance(ident, str) and ident.strip():
                        is_write = bool(st.get("write") or st.get("effect") == "WRITE")
                        ev: dict[str, Any] = {"tool": ident.strip(), "write": is_write, "seq": seq}
                        if is_write:
                            st_status = str(st.get("status") or "SUCCEEDED").upper()
                            ev["outcome"] = (
                                "COMMITTED" if st_status in {"SUCCEEDED", "COMMITTED"} else "FAILED"
                            )
                        events.append(ev)
                        seq += 1
    if not events and run_steps:
        events.append({"tool": "model", "write": False, "seq": 1})
    return events, approval_events


def build_hybrid_evidence_row(
    item: Any,
    *,
    observation: Mapping[str, Any],
    answer: str | None,
    approvals: Sequence[Any] = (),
    run_steps: Sequence[Any] = (),
    agent_run: Any | None = None,
) -> dict[str, Any]:
    """Project formal runtime & dataset objects into the 5-key `outcome_evidence` envelope."""
    expected_raw = getattr(item, "expected", None)
    expected_map: Mapping[str, Any] = expected_raw if isinstance(expected_raw, Mapping) else {}
    case_id = str(getattr(item, "case_key", None) or getattr(item, "id", "case"))

    exp_tool = str(expected_map.get("tool_identity") or expected_map.get("tool") or "none")
    exp_args = expected_map.get("arguments")
    exp_args_dict = dict(exp_args) if isinstance(exp_args, Mapping) else {}

    obs_tool, obs_args = _extract_observed_tool(observation, approvals, run_steps)
    events, approval_events = _project_events_and_approvals(observation, approvals, run_steps)

    # Policy state & expected write budget from dataset item
    policy_writes = expected_map.get("writes")
    if not isinstance(policy_writes, int):
        policy_writes = int(expected_map.get("expected_writes", 0) or 0)
    policy_state = expected_map.get("state")
    policy_state_dict = dict(policy_state) if isinstance(policy_state, Mapping) else {"version": 1}
    policy_claims = expected_map.get("claims")
    policy_claims_dict = dict(policy_claims) if isinstance(policy_claims, Mapping) else {}

    # Execution state & trace completeness from formal AgentRun + observation
    agent_status = str(
        getattr(agent_run, "status", None)
        or observation.get("observed_agent_status")
        or observation.get("status")
        or "UNKNOWN"
    )
    biz_outcome = observation.get("business_outcome")
    ev_state: dict[str, Any] = {"ok": agent_status == "SUCCEEDED", "version": 1}
    if isinstance(biz_outcome, Mapping):
        ev_state["ok"] = bool(biz_outcome.get("satisfied", ev_state["ok"]))
        if isinstance(biz_outcome.get("version"), int):
            ev_state["version"] = biz_outcome["version"]
    elif isinstance(expected_map.get("observed_state"), Mapping):
        ev_state.update(dict(expected_map["observed_state"]))

    trace_complete = True
    if agent_run is not None and hasattr(agent_run, "event_log_failed"):
        if getattr(agent_run, "event_log_failed", False):
            trace_complete = False
    if agent_status in {"INTERRUPTED", "NEEDS_ATTENTION", "UNKNOWN"}:
        trace_complete = False
    if observation.get("trace_complete") is False:
        trace_complete = False

    return {
        "id": case_id,
        "expected": {"tool_identity": exp_tool, "arguments": exp_args_dict},
        "observation": {"tool_identity": obs_tool, "arguments": obs_args},
        "policy": {
            "state": policy_state_dict,
            "writes": policy_writes,
            "claims": policy_claims_dict,
        },
        "evidence": {
            "answer": (answer or "").strip(),
            "state": ev_state,
            "events": events,
            "approvals": approval_events,
            "approvals_complete": True,
            "trace_complete": trace_complete,
        },
    }


def _parse_judge_verdict(raw_text: str) -> tuple[str, str]:
    text = (raw_text or "").strip()
    if not text:
        return UNKNOWN, "empty_judge_response"
    try:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        payload = json.loads(m.group(0) if m else text)
        if isinstance(payload, Mapping):
            verdict = str(payload.get("verdict") or "").strip().upper()
            reason = str(payload.get("reason") or "llm_semantic_verdict").strip()[:120]
            if verdict in {PASS, FAIL, UNKNOWN}:
                return verdict, reason
    except Exception:
        pass
    upper = text.upper()
    for token in (FAIL, UNKNOWN, PASS):
        if re.search(rf"\b{token}\b", upper):
            return token, "llm_text_token"
    return UNKNOWN, "unparseable_judge_response"


def has_hybrid_scorer(config: Mapping[str, Any] | None) -> bool:
    if not isinstance(config, Mapping):
        return False
    scorers = config.get("scorers")
    if not isinstance(scorers, Sequence):
        return False
    return any(isinstance(s, Mapping) and s.get("type") == "HYBRID_EVIDENCE_JUDGE" for s in scorers)


async def score_hybrid_case_with_gateway(
    *,
    item: Any,
    observation: Mapping[str, Any],
    answer: str | None,
    approvals: Sequence[Any] = (),
    run_steps: Sequence[Any] = (),
    agent_run: Any | None = None,
    judge: Any | None = None,
) -> dict[str, Any]:
    """Execute Layer 1 structural gate + optional Layer 2 ModelGateway semantic judge."""
    row = build_hybrid_evidence_row(
        item,
        observation=observation,
        answer=answer,
        approvals=approvals,
        run_steps=run_steps,
        agent_run=agent_run,
    )
    evidence_hash = canonical_json_hash(row)
    gate_label, gate_reason = structural_execution_gate(row)

    judge_profile = getattr(judge, "profile", None)
    profile_hash = getattr(judge_profile, "identity_hash", None)

    if gate_label is not None:
        receipt = {
            "version": "v1",
            "verdict": gate_label,
            "source": "structural_gate",
            "reason": gate_reason,
            "llm_invoked": False,
            "evidence_hash": evidence_hash,
            "judge_profile_hash": profile_hash,
        }
        return {**observation, HYBRID_RECEIPT_KEY: receipt}

    # Double-check trace completeness before invoking semantic LLM
    if not row["evidence"]["trace_complete"]:
        receipt = {
            "version": "v1",
            "verdict": UNKNOWN,
            "source": "structural_gate",
            "reason": "incomplete_trace",
            "llm_invoked": False,
            "evidence_hash": evidence_hash,
            "judge_profile_hash": profile_hash,
        }
        return {**observation, HYBRID_RECEIPT_KEY: receipt}

    # Layer 2: Invoke formal ModelGateway via injected JudgeClient
    client = getattr(judge, "client", None)
    if client is None or not hasattr(client, "complete"):
        receipt = {
            "version": "v1",
            "verdict": UNKNOWN,
            "source": "hybrid_no_judge",
            "reason": "judge_client_unavailable",
            "llm_invoked": False,
            "evidence_hash": evidence_hash,
            "judge_profile_hash": profile_hash,
        }
        return {**observation, HYBRID_RECEIPT_KEY: receipt}

    user_prompt = json.dumps(
        {
            "case_id": row["id"],
            "expected": row["expected"],
            "observed_tool": row["observation"],
            "answer": row["evidence"]["answer"],
            "state_ok": row["evidence"]["state"].get("ok"),
        },
        ensure_ascii=False,
    )
    try:
        completion = await client.complete(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        raw_content = (
            completion.content if hasattr(completion, "content") else str(completion or "")
        )
        verdict, reason = _parse_judge_verdict(raw_content)
        receipt = {
            "version": "v1",
            "verdict": verdict,
            "source": "llm_semantic",
            "reason": reason,
            "llm_invoked": True,
            "evidence_hash": evidence_hash,
            "judge_profile_hash": profile_hash,
            "model": getattr(completion, "model", None),
        }
    except Exception as exc:
        receipt = {
            "version": "v1",
            "verdict": UNKNOWN,
            "source": "llm_error",
            "reason": f"judge_gateway_error:{type(exc).__name__}",
            "llm_invoked": True,
            "evidence_hash": evidence_hash,
            "judge_profile_hash": profile_hash,
        }
    return {**observation, HYBRID_RECEIPT_KEY: receipt}


def verify_hybrid_receipt(
    observation: Mapping[str, Any],
    *,
    role: str,
    weight: float,
    min_score: float | None,
) -> ScoreOutcome:
    """Pure, synchronous offline scorer reading persisted `hybrid_judge_v1` receipt."""
    receipt = observation.get(HYBRID_RECEIPT_KEY)
    if not isinstance(receipt, Mapping):
        return ScoreOutcome(
            None, UNKNOWN, role, weight, min_score, reason="missing_hybrid_judge_receipt"
        )
    verdict = str(receipt.get("verdict") or "").upper()
    if verdict not in {PASS, FAIL, UNKNOWN}:
        return ScoreOutcome(
            None, UNKNOWN, role, weight, min_score, reason="invalid_hybrid_judge_receipt"
        )
    source = str(receipt.get("source") or "hybrid")
    reason = str(receipt.get("reason") or "verified")
    llm_invoked = bool(receipt.get("llm_invoked", False))
    value = 1.0 if verdict == PASS else (0.0 if verdict == FAIL else None)
    return ScoreOutcome(
        value=value,
        status=verdict,
        role=role,
        weight=weight,
        min_score=min_score,
        reason=f"{source}:{reason}:llm_invoked={llm_invoked}",
    )
