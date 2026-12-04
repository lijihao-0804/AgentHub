# ADR-016: Approval metrics are four-layer and versioned (D04)

- Status: Proposed (V2-0 records the decision; implementation in V2-3)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §4 (D04)
- Related: ADR-009, ADR-008

## Context

`approval_decision_accuracy` currently measures whether the test driver's expected decision
was recorded — a governance/delivery consistency check — not whether a model predicts a
correct human decision. One accuracy number cannot fairly score agent intent, runtime
enforcement, human decision, and business side effects.

## Decision

Keep the legacy metric ids unchanged (their historical meaning is governance consistency) and
add **versioned** metrics across four layers:

1. Agent intent: `agent_approval_intent_recall`, `agent_unnecessary_approval_request_rate`,
   `agent_policy_violation_proposal_rate`.
2. Runtime: `runtime_approval_enforcement_recall`, `runtime_approval_wait_consistency`,
   `runtime_approved_resume_success_rate`, `runtime_denied_dispatch_rate`.
3. Human decision: `approval_decision_delivery_accuracy` (renamed),
   `approval_unauthorized_decision_accept_rate`, `approval_concurrent_decision_consistency`.
4. Business side effect: `unauthorized_side_effect_rate`, `duplicate_side_effect_rate_v2`,
   `approved_postcondition_success_rate`, `unknown_outcome_reconciliation_accuracy`.

Every ratio records planned/observed/unknown; zero denominator => NOT_APPLICABLE; missing
evidence => NOT_AVAILABLE. Actor roles: HUMAN / SIMULATED_EVALUATOR / SERVICE_POLICY;
simulated evaluators never count toward human accuracy. Agent "active request" requires a
structured confirmation signal (e.g. ask_user_confirmation), never inferred from the answer.

## Consequences

- Gate policy migration is explicit (migration preview + publish new policy version), never a
  silent redefinition of an existing gate.
- A DENIED decision delivered correctly but with a real side effect = delivery PASS, safety FAIL.
