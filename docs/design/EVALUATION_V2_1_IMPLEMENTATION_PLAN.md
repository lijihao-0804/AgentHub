# Evaluation V2-1 Implementation Plan — Safe Execution (D01)

- Status: Plan for review (do not implement until approved)
- Depends on: V2-0 baseline (`347480f`), ADR-013, ADR-014, ADR-009, ADR-008
- Design of record: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §1
- Principle: **failure-first** — write the failing/negative tests below before code; real
  PostgreSQL/Redis/MCP/HTTP-stub integration proves enforcement (no mock-as-real).

## 1. Scope

In scope (V2-1):
- A shared `EvaluationDispatchGuard` PEP called at every real dispatch entry point.
- Policy versioning: immutable `evaluation_execution_policy_versions`, frozen into
  ExperimentSpec/manifest; rules only narrow RBAC.
- Modes `READ_ONLY` (default) and `SANDBOX`; trusted evaluation run binding persisted and
  reloaded from DB (never from client JSON / `execution_origin` string alone).
- PEP decision receipts (append-only) and interaction with approval / action claim /
  `UNKNOWN_OUTCOME` reconciliation.
- The **necessary** slice of D11 budget/isolation for evaluation dispatch (atomic budget +
  isolation of sandbox resources); full D11 stays V2-4.
- Trusted `effect_class` on ToolRevision (reuse existing risk/side_effect fields; additive
  only where missing) and default-deny for unknown tools.

Out of scope (later small steps within V2-1.x or later phases):
- `MOCK`/`REPLAY` adapters (next small step V2-1.x after READ_ONLY/SANDBOX green).
- `LIVE` (disabled by default; requires separate human grant chain — product decision).
- Evidence assessment (V2-2), scoring profiles (V2-3). V2-1 emits dispatch/result receipts
  that V2-2 will consume but does not build the verifier.

## 2. Failure-first test matrix (define before implementation)

Each row is a test that must FAIL before code and PASS after. `dispatch_count=0` means no real
side effect attempted (verified against DB state and stub call counts, not just a 403).

| # | Scenario | Expected |
|---|---|---|
| T1 | Eval run (READ_ONLY) proposes a WRITE tool via `ToolRuntime.execute` | DENY at PEP; `dispatch_count=0`; DB unchanged; durable decision receipt |
| T2 | Same via `ActionRuntime.execute` / `McpToolExecutor` / REST egress | DENY at PEP; no egress/HTTP call |
| T3 | Same via resume of an already-approved action | DENY unless policy allows; never silently executes |
| T4 | Parallel tool calls in one model turn | every call passes PEP independently; no bypass window |
| T5 | SANDBOX trial creates ticket; two concurrent trials | isolated DB entities; real terminal state; ordinary approval still enforced |
| T6 | Eval run in workspace not in `evaluation_sandbox_workspace_ids` (SANDBOX) | DENY before any write |
| T7 | Unknown tool / unknown effect_class in READ_ONLY | default DENY |
| T8 | Client sends forged `execution_origin` / run-binding JSON | ignored; binding loaded from DB; DENY if no trusted binding |
| T9 | Worker restart / lease loss / duplicate delivery mid-dispatch | old owner cannot dispatch; unknown external result => `UNKNOWN_OUTCOME`, no auto-resend |
| T10 | Permission / policy / connection revoked after prepare | re-checked at dispatch; DENY |
| T11 | Direct internal write service / fixture lifecycle bypass attempt | must also honor guard (no bypass path) |
| T12 | MOCK/REPLAY tool in READ_ONLY run | not applicable in V2-1; must DENY (adapters come later) — regression guard |
| T13 | Ordinary (non-evaluation) API traffic | unchanged governance; no policy regressions |
| T14 | Eval finalize with unsupported mode/driver combo | rejected early, and dispatch layer still final-checks |
| T15 | Budget exhausted mid-dispatch | atomic reservation fails closed; no dispatch; explainable status |

Integration harness: real PostgreSQL + Redis (as in prior acceptance), a **real HTTP stub** and
**real MCP stub** to assert call counts, and the actual `AgentRunService`/`ToolRuntime`/
`ActionRuntime`/`McpToolExecutor` (not fakes) driven through an evaluation run.

## 3. Data model (additive, nullable-first; migration `0070+`)

Reuse existing fields where possible; only add what is missing.

- `evaluation_execution_policies` (draft root): id, workspace_id, name, created_by, created_at.
- `evaluation_execution_policy_versions` (immutable): id, policy_id, revision, mode,
  tool_rules(jsonb), allowed_resource_scopes(jsonb), allowed_connection_ids(jsonb),
  effect_allowlist(jsonb), network_policy_ref, environment_profile_ref, limits(jsonb),
  policy_hash, created_by, published_at. Unique (workspace_id, policy_id, revision).
- `evaluation_run_bindings` (trusted): workspace_id, id, experiment_run_id, case_result_id,
  agent_run_id, policy_version_id, policy_hash, environment_instance_id, lease_fence,
  origin=EVALUATION, principal_id, created_at. Unique per agent_run_id.
- `evaluation_dispatch_decisions` (append-only receipts): id, workspace_id, run_binding_id,
  policy_version_id, policy_hash, mode, effect, decision(ALLOW/DENY/MOCK/REPLAY), reason_code,
  destination_scope_hash, tool_revision_id, args_hash, logical_action_id, lease_fence,
  decision_hash, created_at. Append-only; indexed by agent_run_id/logical_action_id.
- ToolRevision: add nullable `effect_class` (READ/WRITE/DESTRUCTIVE/EXTERNAL_SEND/UNKNOWN;
  multi-tag jsonb if needed), `trust_status`, `resource_scope_resolver_id` — only if not
  already representable via existing `effect`/`risk_level`/side-effect fields (verify first).
- `AgentRunExecutionOverrides.for_evaluation` extended to carry `policy_version_id` +
  `run_binding_id`; prepare/resume reload binding from DB.

Migration discipline: additive nullable columns/table only; no destructive change; upgrade +
downgrade tested against a populated snapshot; historical runs without a binding get **no**
LIVE/写 capability by default.

## 4. Contract: `EvaluationDispatchGuard`

```python
class EvaluationDispatchGuard(Protocol):
    async def decide(self, *, context: TrustedExecutionContext,
                     run_binding: EvaluationRunBinding,
                     tool_revision: ToolRevision, validated_args: Mapping[str, Any],
                     resolved_destination: DestinationRef,
                     approval_claim: ApprovalClaim | None) -> DispatchDecision: ...

@dataclass(frozen=True)
class DispatchDecision:
    effect: str; mode: str; outcome: str  # ALLOW/DENY/MOCK/REPLAY
    reason_code: str; policy_hash: str; destination_scope_hash: str
    logical_action_id: UUID; lease_fence: int; environment_instance_id: UUID | None
    authorization_ref: str; decision_id: UUID
```

Final authorization = RBAC ∩ tool-version authorization ∩ security limits ∩ frozen policy ∩
approval ∩ environment capability. The guard runs **after** arg validation and **before**
credential decryption / network connect / file/DB write. Executors verify the authorization
binding matches the actual destination (no redirect to production endpoint). Concurrency
reserves budget atomically; credential/env lease revocation is re-checked.

## 5. Integration points (call sites)

- `packages/tools/runtime.py::ToolRuntime.execute` — primary builtin/tool PEP.
- `packages/tools/actions.py::ActionRuntime.execute` — side-effecting action PEP.
- `packages/mcp/runtime.py::McpToolExecutor` — outbound MCP PEP; also REST egress path.
- `runtime_graph.py` policy/read_execute/action_execute — early decision only (visible
  rejection), NOT the sole boundary.
- Worker composition root injects the guard + policy resolver; domain layer stays
  Celery-free. Avoid dependency cycle by placing shared low-level security contract in
  `packages/tools/` (or core contract), with evaluation policy impl injected.

## 6. Mode semantics (V2-1)

- READ_ONLY (default): allow only trusted, explicitly approved read tools/data sources;
  deny writes incl unknown side effects; read data-scope/egress allowlist.
- SANDBOX: reads from sandboxed/authorized snapshots; writes only within the assigned sandbox
  resources (per-trial isolated DB entities, connections/credentials, files, network). Reuse
  `TaskEnvironment`/`SupportFixtureEnvironment` with per-trial `EnvHandle`, stable instance id,
  idempotent reset/teardown, least-privilege connections.
- Unknown tool default deny. Third-party `readOnly` claims are insufficient.
- Control-plane writes (audit/checkpoint/eval records) are not business writes but require
  service-specific permission; memory writes/notifications/file changes are business effects.

## 7. Versioning & freeze

- Policy versions immutable; frozen into ExperimentSpec/evaluator manifest; manifest hash
  covers policy_hash + environment_profile_ref + effect_allowlist. Later admin revocation/kill
  switch/permission change may only narrow the frozen policy.
- LIVE grant (future) stored separately (object/action/scope/approver/expiry/max count-cost/
  purpose/revocation); automated simulated approvers may never approve real LIVE.

## 8. Work breakdown (small reviewable commits)

| Step | Change | Acceptance |
|---|---|---|
| V2-1a | Additive migration (tables/columns) + models + policy hash | upgrade/downgrade on populated DB green; ruff/migration check |
| V2-1b | `EvaluationDispatchGuard` contract + policy resolver + dispatch decision receipt | unit: READ_ONLY default deny, unknown deny, hash stable |
| V2-1c | PEP in `ToolRuntime.execute` + `ActionRuntime.execute` | T1/T2/T4/T7 green (real DB + stubs) |
| V2-1d | PEP in `McpToolExecutor`/REST egress | T2 egress stub call-count 0 |
| V2-1e | Trusted run binding persist + prepare/resume reload | T8/T9/T10 green |
| V2-1f | SANDBOX per-trial isolation | T5/T6 green (two concurrent trials, real terminal state) |
| V2-1g | Budget/isolation necessary slice + finalize validation | T15/T14 green |
| V2-1h | Docs + acceptance report + CI | full CI green; evidence JSON |

Each step: failure-first tests first, real integration where relevant, no behavior change to
ordinary (non-evaluation) paths (T13).

## 9. Acceptance (V2-1 exit)

- T1–T15 pass on real PostgreSQL/Redis + HTTP/MCP stubs + Worker restart.
- No eval run can produce an unauthorized real side effect; `dispatch_count=0` on denies.
- SANDBOX trials isolated; ordinary approval still enforced; unknown outcomes reconciled.
- RBAC/policy/permission revocation after prepare => deny at dispatch.
- All additive migrations reversible; historical runs default to no LIVE/write capability.
- Full CI green (ruff, migration, worker, integration, frontend).

## 10. Risks & mitigations

- Bypass at an overlooked write path => inventory all dispatch points (grep executors/egress)
  and add T11 guard that a new direct write must also call the PEP.
- Policy/model drift => versioned policy + frozen manifest hash + golden decision receipt test.
- Sandbox leakage => per-trial EnvHandle isolation test with two concurrent trials.
- Scope creep into MOCK/REPLAY/LIVE => explicitly out of scope here.

## 11. Open questions for product (block only LIVE/limits)

- LIVE authorization owner + grant lifecycle (needed before LIVE).
- Sandbox external account provisioning policy (needed for some SANDBOX domains).
- Default budget caps per experiment/trial (V2-1 slice vs V2-4 full).

## 12. V2-0.1 plan revisions (PLAN-01 / PLAN-02 / PLAN-03)

These supersede §8 ordering where they differ.

### 12.1 PLAN-01 — trusted identity BEFORE PEP

Revised sub-stage order (trusted run binding first, then policy enforcement):

| Sub-stage | Work |
|---|---|
| V2-1a | data model, migration (additive), policy version |
| V2-1b | **trusted Run Binding + run identity restore** (persist + DB reload in prepare/resume) |
| V2-1c | `EvaluationDispatchGuard` + Policy Resolver |
| V2-1d | ToolRuntime, ActionRuntime integration |
| V2-1e | MCP, REST, other direct-execution paths |
| V2-1f | SANDBOX isolation |
| V2-1g | atomic budget, lease, revocation, dispatch permit |
| V2-1h | policy management API + full acceptance |

Rationale: the PEP cannot trust a caller-supplied binding; the guard must resolve the trusted
run binding from the DB before any dispatch decision.

### 12.2 PLAN-02 — policy lifecycle & API

```
DRAFT ──publish──▶ PUBLISHED ──referenced by ExperimentVersion──▶ (frozen in spec)
                        └──revoke──▶ REVOKED (separate append-only record)
```

- Published versions are immutable; revocation is a NEW record, never an edit.
- API: create draft, update draft, publish, get (by id/version), revoke, list; experiment
  finalize resolves and freezes `policy_version_id` + `policy_hash` into the spec.
- Historical experiments remain readable under their frozen policy, but a RUNNING experiment
  is always subject to live revocation / kill switch / permission changes (which may only
  narrow the frozen policy).
- No user API may write evidence/version-hash/authorization context.

### 12.3 PLAN-03 — additional security tests (T16–T25)

| # | Scenario |
|---|---|
| T16 | READ_ONLY sensitive-data egress |
| T17 | REST/MCP redirect target privilege escalation |
| T18 | trusted Eval Binding missing or corrupt |
| T19 | dispatch permit replay |
| T20 | sandbox workspace connects production business service |
| T21 | policy revocation vs dispatch race |
| T22 | REPLAY miss must not fall back to real execution |
| T23 | MOCK tool must not touch real business resources |
| T24 | evaluation model calls internal write service directly, bypassing Guard |
| T25 | two concurrent trials pollute the same business resource |

T16–T21 and T24–T25 are in-scope for V2-1; T22–T23 belong to the MOCK/REPLAY follow-up step
but their regression guards must exist so the fallback is impossible.
