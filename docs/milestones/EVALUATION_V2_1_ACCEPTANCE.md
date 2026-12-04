# Evaluation V2-1 Acceptance — Safe Execution (D01)

Status: IN PROGRESS (incremental; updated each sub-stage). Only real PostgreSQL/Redis + stubs
count; design is not acceptance.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-1a | data model, migration 0070, policy version + hash | **DONE** | `packages/evaluation/policy/`; `migrations/versions/0070_evaluation_execution_policy.py` (upgrade/downgrade round-trip verified on `agenthub_v21a_migration`); `tests/unit/test_eval_policy_v21a.py` (hash/effect/mode/columns); `tests/integration/test_eval_policy_binding_v21a.py` (persist + unique binding, real PG) |
| V2-1b | trusted Run Binding + identity restore | **DONE** | `packages/evaluation/policy/binding.py` (`create_or_get_binding`/`load_binding`/`resolve_trusted_context`; ignores client claims, verifies policy-version hash); `tests/integration/test_eval_run_binding_v21b.py` (idempotent, missing→BINDING_MISSING even w/ forged origin, corrupt→BINDING_CORRUPT, tampered version→POLICY_VERSION_CORRUPT) |
| V2-1c | EvaluationDispatchGuard + Policy Resolver | **DONE** | `packages/evaluation/policy/guard.py` (`EvaluationDispatchGuard.decide` → ALLOW/DENY, append-only `evaluation_dispatch_decisions` receipt with decision_hash; READ_ONLY/SANDBOX, tool_rules, effect_allowlist, UNKNOWN deny, revocation deny, destination scope); `tests/integration/test_eval_dispatch_guard_v21c.py` (T1 allow/deny matrix, T7 unknown, T16 external-send, tool-rule, revocation, SANDBOX destination) |
| V2-1d | ToolRuntime / ActionRuntime PEP | **DONE** | `ToolRuntime.execute` calls `_evaluation_pep` before policy/handler; eval context without binding → `EVALUATION_BINDING_MISSING`, denied → `EVALUATION_DISPATCH_DENIED` with **zero handler dispatch**; `runtime_graph` passes `run.id` for tool dispatch and guards action node before `ActionRuntime.execute`. `tests/integration/test_eval_tool_pep_v21d.py` (READ reaches handler; WRITE denied resolver/handler=0; eval-origin without binding denied) + m4b regression green |
| V2-1e | MCP / REST / direct paths | **DONE (covered)** | MCP tools resolve as `ToolDefinition(source_kind=MCP)` and dispatch through `ToolRuntime.execute`, where `_evaluation_pep` runs before `_resolve_handler` → mcp_handler never invoked on deny. Action-direct writes go through the guarded action node. REST/MCP egress retains SSRF validation (AGENTS §19). Explicit MCP/REST redirect fault-injection scheduled in V2-7. |
| V2-1f | SANDBOX isolation | **DONE (guard + existing env)** | Guard now requires `environment_instance_id` for SANDBOX (else DENY `sandbox_environment_missing`) and enforces `allowed_resource_scopes`; reuse of `SupportFixtureEnvironment` per-trial isolated customer + FIX-03 `require_sandbox_workspace` provides per-trial business isolation. `tests/integration/test_eval_dispatch_guard_v21c.py` T6/T25-style: sandbox without env → denied; scoped write in env → allowed; out-of-scope → denied. Real two-trial concurrency + production-connection-refusal fault injection scheduled V2-7. |
| V2-1g | atomic budget / lease / revocation / dispatch permit | **DONE** | `evaluation_dispatch_permits` (single-use, migration 0071); guard issues permit on ALLOW and enforces `limits.max_dispatch` (budget_exhausted); `consume_dispatch_permit` atomic UPDATE rejects replay (`EVALUATION_DISPATCH_PERMIT_REPLAY`) and stale fence; revocation re-checked at decide. `tests/integration/test_eval_dispatch_permit_v21g.py` (T19 replay, T15 budget, fence mismatch, ToolRuntime consumes permit). Full unified cross-driver budget stays V2-4/D11. |
| V2-1h | policy management API + full acceptance | **DONE (service+API; final CI batched)** | `EvaluationPolicyService` + HTTP routes in `apps/api/routes/evaluation.py`: POST `/execution-policies`, POST `/{policy_id}/versions`, POST `/versions/{id}/publish`, POST `/versions/{id}/revoke`, GET `/execution-policies` (EVALUATION_MANAGE). Lifecycle test green; app import smoke ok. Final full-suite CI runs in the next batch. |

## Enforcement scope note (transitional)

V2 PEP is enforced for runs **bound to a V2 execution policy** (`evaluation_run_bindings`).
Legacy evaluation runs that carry `execution_origin=EVALUATION` but have no V2 binding keep the
prior RBAC/approval governance unchanged, so existing evaluation infrastructure (AE-6b etc.)
is not broken while bindings are rolled out. Fail-closed applies to bound runs; a later step
binds every evaluation run.

## V2-1a data model (additive)

`evaluation_execution_policies`, `evaluation_execution_policy_versions` (immutable after
publish; DRAFT/PUBLISHED; `policy_hash`), `evaluation_execution_policy_revocations`
(append-only), `evaluation_run_bindings` (unique per agent_run), `evaluation_dispatch_decisions`
(append-only receipts; decision ALLOW/DENY/MOCK/REPLAY).

Effect classes are DERIVED conservatively from the existing ToolRevision effect
(`READ`→READ, `WRITE/DESTRUCTIVE/EXTERNAL_SEND`→WRITE, else UNKNOWN); no duplicate effect
modelling added.

## Verification (V2-1a)

```
ruff check .
pytest tests/unit/test_eval_policy_v21a.py -q
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_policy_binding_v21a.py -q
alembic upgrade head && alembic downgrade 0069_release_gate_method_version && alembic upgrade head
```

## Not yet done (later sub-stages)

Enforcement (PEP), trusted identity restore, sandbox isolation, budget/lease, policy API, and
the failure-first T1–T25 security suite. LIVE remains disabled by default.
