# Evaluation V2-0 Baseline & Freeze

- Baseline main SHA: `347480fc7b831f0e25a620d383d3b90d999fcae4`
- Design of record: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md`
- CI (push, this SHA): GitHub Actions run **47339763628** — `backend: success`, `frontend: success`
- Migrations head: `0069_release_gate_method_version`
- Registry metrics: **67** (see `docs/design/EVALUATION_METRIC_DICTIONARY_V1.md`)
- Tests at baseline: **2687** unit (`tests/unit`) / **583** integration (`tests/integration`)
- V2-0 changes are **documentation + golden fixtures only** (no product behavior change).

## 1. Why V2-0 exists

V2-0 is a baseline and freeze, not a feature. It records the exact current state so later V2
phases can prove they do not silently change historical results, and it captures the ADR
decisions that the later phases implement. The prior review cycle (FIX-01..FIX-20) is fully
closed with green CI; V2-0 does not reopen those fixes.

## 2. Reusable assets (do NOT re-implement)

| Area | Existing code | Reuse for |
|---|---|---|
| Agent runtime | `packages/agent_runtime/runtime_service.py` (`AgentRunService`), `runtime_graph.py`, `runtime_projection.py` (`for_evaluation`) | run binding, resume/cancel, prepare |
| Tool dispatch | `packages/tools/runtime.py::ToolRuntime.execute`, `packages/tools/actions.py::ActionRuntime.execute`, `packages/mcp/runtime.py::McpToolExecutor` | V2-1 PEP call sites |
| Approval | `packages/approvals/service.py` (`decide`, `cancel_pending_for_run`, `cancel_pending_in_session`), run status machine | V2-3 D04, V2-1 approval interaction |
| Idempotency/reconcile | logical_action_id, `UNKNOWN_OUTCOME`, `reconcile.py` | V2-1 unknown-outcome handling |
| Evaluation core | `packages/evaluation/models.py`, `metrics.py` (`EvaluatorRegistry`, 67 metrics), `observed_metrics.py`, `trajectory.py`, `drivers.py`, `runner.py`, `scenario_runner.py`, `metrics_service.py`, `release_gate.py` | V2-3 D03/D04/D07 |
| Judge | `packages/evaluation/judge.py`, `judge_calibration.py` | V2-4 D05 |
| Environment | `packages/evaluation/environment.py`, `SupportFixtureEnvironment`, `ScriptedUserSimulator` | V2-1 SANDBOX, V2-6 D09 |
| Online | `packages/evaluation/online_experiment.py` | V2-6 D08 |
| Holdout/budget | holdout exposure index, `case_budget_*` | V2-5 D10, V2-1 D11 subset |

## 3. ADR index (V2 decisions recorded in V2-0)

- ADR-013 Evaluation execution policy enforced at tool dispatch (D01) — Accepted
- ADR-014 Evidence provenance auto-derived (D02) — Accepted
- ADR-015 Composite scoring Scorer/Profile/Reducer (D03) — Proposed
- ADR-016 Approval metrics four-layer versioned (D04) — Proposed
- ADR-017 Judge calibration prerequisite (D05) — Proposed
- ADR-018 History re-score/re-gate append-only (D06) — Proposed
- ADR-019 Retrieval component vs runtime global ranking (D07) — Proposed
- ADR-020 Online evaluation observe-first (D08) — Proposed

## 4. Compatibility golden fixtures

`tests/evaluation/golden/legacy_metrics_v1.json` + `tests/unit/test_evaluation_golden_fixtures.py`
freeze deterministic evaluator outputs (`evaluate_knowledge_qa`, `evaluate_retrieval`,
`evaluate_multi_step` structured). Any change in status/value fails the test; a version bump
(not a history rewrite) is required. This is the guardrail for V2-3 D03 (legacy profile must
stay byte-compatible).

## 5. FIX closure status (prior cycle)

FIX-01..FIX-20 closed and merged; CI green at baseline SHA. Highlights relevant to V2:
`latency-v2`, `release_gate_v2` + `method_version` bound into decision hash (FIX-20),
multi-KB order-invariant ranking (FIX-17), unified `AgentRunService.cancel` closes pending
approvals atomically (FIX-19). See `docs/reviews/AGENTHUB_EVAL_AUDIT_FIX_2026-12.md`.

## 6. Capability / gap matrix (D01–D12)

| Design item | Current capability | Gap to close | Phase |
|---|---|---|---|
| D01 execution policy | `execution_origin==EVALUATION`, `evaluation_sandbox_workspace_ids` check in worker/drivers | No shared PEP at all dispatch points; no policy version table; no READ_ONLY/SANDBOX enforcement at `ToolRuntime/ActionRuntime/McpToolExecutor`; no trusted run binding | **V2-1** |
| D02 evidence provenance | `evidence_level`, run/step/approval facts, snapshots | No multi-dimensional provenance, no `evaluation_evidence_records/assessments`, no verifier; level user-authored | V2-2 |
| D03 scoring | `EvaluatorRegistry`, 67 metrics, category evaluators, `task_success` | No Scorer Registry/ProfileVersion/Reducer; hard/soft/safety not separated | V2-3 |
| D04 approval metrics | `approval_*` accuracy metrics | No four-layer versioned metrics/actor roles | V2-3 |
| D05 judge | `judge.py`, ensembles, calibration module | No calibration-as-prerequisite gating/report binding | V2-4 |
| D06 re-score/regate | `method_version`, `release_gate_v2` (FIX-20) | No `evaluation_scoring_runs`/regate API/`supersedes` | V2-5 |
| D07 multi-KB retrieval | `retrieval_observation`, FIX-17 order-invariant union | No explicit SINGLE/COMPONENT/RUNTIME scopes; no union_recall metric; per-binding evidence partial | V2-3 (with FIX-17 base) |
| D08 online | `online_experiment.py` A/B guardrail | No sampling/outbox/reference-free scoring/review loop | V2-6 |
| D09 environment | `TaskEnvironment`, `SupportFixtureEnvironment` | No registry/versioned capability manifest | V2-6 |
| D10 holdout | holdout exposure index | Pre-registration + budget policy incomplete | V2-5 |
| D11 budget | case budget, pricing, ModelCallAttempt | Not applied to all drivers/scorers | V2-1 subset + V2-4 |
| D12 external bench/UI | basis exists (`docs/benchmark`, RAG experiments) | BFCL/τ-bench scaffolds, profile UI | V2-6 |

## 7. Deferred product decisions (need explicit sign-off before relevant phase)

- Whether LIVE is ever opened, and the authorized approver(s).
- Production-sample retention and external Judge licensing.
- Per-business Profile hard thresholds and human-labeling resources (D05).
- HOLDOUT exposure budget per release cycle (D10).
- Online daily cost caps and alert SLAs (D08).

## 8. Reproduce

```
ruff check .
pytest -m "not integration" -q
AGENTHUB_TEST_DATABASE_URL=... AGENTHUB_REDIS_URL=... pytest -m integration -q
pytest tests/unit/test_evaluation_golden_fixtures.py -q   # compatibility freeze
```
