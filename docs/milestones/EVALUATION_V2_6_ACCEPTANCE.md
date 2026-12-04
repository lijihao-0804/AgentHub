# Evaluation V2-6 Acceptance — Continuous Eval & Platform (D08/D09/D12)

Status: IN PROGRESS. Online observe-first foundation done; environment registry/benchmarks/UI next.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-6a | online observe-first (sampling/policy/sample) | **DONE (foundation)** | deterministic thread-clustered `hmac` sampling (`online/sampling.py`), `evaluation_online_policies` + `evaluation_online_samples` (migration 0078), `OnlineEvaluationService` idempotent per source_run. Unit + real-PG test. Default disabled (sample_rate 0). |
| V2-6b | reference-free online scorers + outbox + review loop | **DONE (scorers+outbox)** | `online/scoring.py` (reference-based → NOT_APPLICABLE; safety/refusal/latency proxy) + `OnlineEvaluationService.process_sample` idempotent outbox (replay no-op). 2 unit + real-PG test. Failure→DatasetDraft auto-loop next. |
| V2-6c | environment registry (D09) | **DONE** | `evaluation_environment_profiles` (migration 0079) + `EnvironmentRegistryService.register/publish` (versioned capability_manifest + resource_scope, DRAFT→PUBLISHED). Real-PG test. |
| V2-6d | external benchmarks (D12) | **PARTIAL (adapters)** | `benchmarks/adapters.py`: BFCL/SciFact schema adapters with source/version/license/transform metadata; unsupported schema/source rejected. Datasets/licensing are external (blocker) — no bundled data committed. |
| V2-6e | evaluation UI | **PARTIAL (read-only API + test)** | Endpoints `/calibration-runs`, `/online-policies`, `/environment-profiles`, `/scoring-runs/{source_run_id}`; real-PG API integration test verifies data shape + wrong-workspace 403/404. Frontend pages next; no page-only features. |

## Rules

- Observe existing production runs only; never re-execute to score. Sampling default off.
- No synchronous judge in request path; sensitive workspaces default no external judge.
- Reference-based online scorers are NOT_APPLICABLE; only proxy/observed quality is claimed.

## Verification

```
pytest tests/unit/test_eval_online_sampling_v26.py -q
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_online_v26.py -q
alembic upgrade head && alembic check
```
