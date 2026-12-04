# Evaluation V2-6 Acceptance — Continuous Eval & Platform (D08/D09/D12)

Status: IN PROGRESS. Online observe-first foundation done; environment registry/benchmarks/UI next.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-6a | online observe-first (sampling/policy/sample) | **DONE (foundation)** | deterministic thread-clustered `hmac` sampling (`online/sampling.py`), `evaluation_online_policies` + `evaluation_online_samples` (migration 0078), `OnlineEvaluationService` idempotent per source_run. Unit + real-PG test. Default disabled (sample_rate 0). |
| V2-6b | reference-free online scorers + outbox + review loop | **PARTIAL (scorers DONE)** | `online/scoring.py::score_online_observation`: reference-based scorers → NOT_APPLICABLE; safety/refusal/latency proxy computed; unknown → NOT_AVAILABLE. 2 unit tests. Outbox worker + failure→DatasetDraft loop next. |
| V2-6c | environment registry (D09) | **DONE** | `evaluation_environment_profiles` (migration 0079) + `EnvironmentRegistryService.register/publish` (versioned capability_manifest + resource_scope, DRAFT→PUBLISHED). Real-PG test. |
| V2-6d | external benchmarks (D12) | TODO | BFCL/SciFact adapters (source/version/license/transform) — external datasets may block |
| V2-6e | evaluation UI | TODO | build only on real backend; no page-only features |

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
