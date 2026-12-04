# Evaluation V2-3 Acceptance — Composite Scoring (D03/D04/D07)

Status: IN PROGRESS. Coverage so far: scorer registry, profile persistence, reducer.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-3a | Scorer protocol/Registry/version binding | **DONE** (registry + persistence) | `packages/evaluation/scoring/registry.py` (fixed `SCORER_TYPES`/`SCORER_ROLES`, `validate_scorer_spec`, `validate_profile_config`, `profile_config_hash`); `evaluation_profiles` + `evaluation_profile_versions` (migration 0073, immutable revisions). Unit + real-PG uniqueness test. |
| V2-3b | EvaluationProfile lifecycle & config schema | **PARTIAL** (schema done; service DRAFT/PUBLISH next) | config schema validated; profile rows persist; lifecycle service + API pending |
| V2-3c | Score Reducer (hard+soft) | **DONE** | `scoring/reducer.py` separates task_success / quality_score / safety_verdict; hard/safety failures never compensated; missing required → INCONCLUSIVE; missing soft → quality NOT_AVAILABLE (no renormalize); quality threshold. 7 unit tests. |
| V2-3d | Legacy evaluator compatibility adapter | **DONE** | `scoring/legacy.py::evaluate_legacy_category` reproduces the existing `metrics.evaluate_*` outputs; test compares against `tests/evaluation/golden/scorer/*` (unchanged). `legacy_profile_config` versioned LEGACY profile. |
| V2-3e/f | deterministic/numeric/structured/business/artifact/trajectory scorers | **DONE (deterministic)** | `scoring/scorers.py`: STRUCTURED_ASSERTION (fixed op allowlist EQ/NE/GT/GTE/LT/LTE/IN/CONTAINS/EXISTS/COUNT_EQ/SCHEMA_VALID; no user code), BUSINESS_POSTCONDITION (independent env state; UNKNOWN if absent), ARTIFACT_CHECK (hash/min_size), TOOL_CONTRACT, TRAJECTORY_CONSTRAINT (wraps real trajectory evaluator). NUMERIC_TOLERANCE already in numeric.py. 5 unit tests. |
| V2-3g | approval four-layer metrics (D04) | **DONE** | `scoring/approval_metrics.py` computes 14 versioned metrics across Agent intent / Runtime governance / Human decision / Business side-effect layers; registered as `approval-v2` RATE definitions in `EvaluatorRegistry` (81 metrics total). Zero denom → NOT_APPLICABLE, missing evidence → NOT_AVAILABLE; legacy `approval_*` ids untouched. 3 unit tests + registry presence. |
| V2-3h | multi-KB scoring scopes (D07, CLOSE-05/06) | **DONE (component + runtime)** | component_metrics (per-KB + macro/micro + order-invariant union_recall); `runtime_evidence_metrics` (context recall/precision/coverage; global MRR only when a real runtime global ranking is supplied, else NA); `answer-normalize-v2`. |
| V2-3i/j | profile templates + API/UI | **PARTIAL (templates+service+API+adapter DONE)** | templates + `EvaluationProfileService` + HTTP `/profiles` create/revision/publish/list + `/profile-templates`; `scoring/profile_scoring.py::score_legacy_case` reduces LEGACY evaluator output to task_success/quality/safety (2 unit tests). Runner pipeline wiring (default LEGACY profile) + UI next. |

## Rules enforced

- Hard REQUIRED/SAFETY failure => FAIL regardless of soft quality.
- Missing required evidence => INCONCLUSIVE (never PASS).
- Soft quality = weighted average of applicable scores; missing applicable scores are not
  renormalized (quality NOT_AVAILABLE).
- Profile configs validated (fixed scorer type/role allowlist, finite [0,1] thresholds/weights)
  and frozen into `profile_hash`; published versions immutable (revisions additive).

## Verification

```
pytest tests/unit/test_eval_scoring_v23.py -q          # 7 pass
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_profile_v23.py -q  # pass
alembic upgrade head && alembic check
```
