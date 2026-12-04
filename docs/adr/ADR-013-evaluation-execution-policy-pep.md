# ADR-013: Evaluation execution policy enforced at the tool-dispatch layer (D01)

- Status: Accepted (PEP-at-dispatch confirmed by product; scope details default)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §1 (D01)
- Related: ADR-008 (tool side-effect semantics), ADR-009 (approval/run status)

## Context

Evaluation runs must not be able to reach production side effects just because they reuse
the ordinary Runtime. Today `execution_origin == EVALUATION` and an
`evaluation_sandbox_workspace_ids` check exist, but they are enforced only in specific
drivers/worker paths, not at every real dispatch point. A policy enforced only in the
LangGraph node or in the evaluation driver is bypassable via direct `ToolRuntime.execute`,
`ActionRuntime.execute`, `McpToolExecutor`, REST egress, resume, or worker re-dispatch.

## Decision

Enforce the evaluation execution policy at the **final dispatch point (PEP)**, and keep the
decision logic as a typed in-process **PDP** (`EvaluationDispatchGuard`). The nodes in
`runtime_graph.py` remain early planning/visible-rejection points, not the security
boundary. The guard is called from `packages/tools/runtime.py`, `packages/tools/actions.py`,
`packages/mcp/runtime.py`, and any internal direct write / fixture lifecycle path.

Default mode is `READ_ONLY`. Modes: `READ_ONLY`, `SANDBOX`, `MOCK`, `REPLAY`, `LIVE`
(LIVE disabled by default, requires separate human grant). Rules only narrow current RBAC,
never widen it. Final authorization = RBAC ∩ tool-version authorization ∩ security limits ∩
frozen evaluation policy ∩ approval ∩ environment capability.

## Consequences

- A real write that cannot be atomically confirmed stays `UNKNOWN_OUTCOME` and is
  reconciled; never auto-resent. Only confirmed-not-dispatched may retry.
- The evaluation binding (workspace/experiment_run/case_result/agent_run/policy_version/
  environment/lease_fence/origin) is a trusted server-side context loaded from DB, not a
  client JSON claim or bare `execution_origin` string.
- MOCK/REPLAY use isolated adapters; `REPLAY_MISS` never falls back to a real call.
- Adds an append-only `evaluation_execution_policy_versions` table and PEP decision
  receipts (see V2-1 plan). No parallel agent runtime is introduced.

## Alternatives rejected

- Enforcing only in the evaluation driver / LangGraph nodes: bypassable at other dispatch
  entry points.
- External OPA service: unnecessary distributed burden for the first version; a typed
  Python PDP suffices behind a stable `EvaluationDispatchGuard` contract.
