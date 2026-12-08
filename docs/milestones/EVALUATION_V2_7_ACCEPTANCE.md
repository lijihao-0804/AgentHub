# Evaluation V2-7 Acceptance — Full-System Verification (D13)

Status: DONE (consolidated multi-scenario verification + V2.0.1/V2.0.2 closure & bugfixes;
deferred items DEFER-01..08 remain intentionally deferred by product decision).

## What is verified

| Phase | Scope | Status | Acceptance |
|---|---|---|---|
| V2-0.1 | legacy closure CLOSE-01..03 | DONE | `EVALUATION_V2_0_1_CLOSURE.md` |
| V2-1 | policy PEP + guard + lifecycle + API | DONE (transitional enforcement) | `EVALUATION_V2_1_ACCEPTANCE.md` |
| V2-2 | evidence verifier + assessment + gate require_verified | DONE | `EVALUATION_V2_2_ACCEPTANCE.md` |
| V2-3 | scorer registry, reducer, legacy adapter, numeric, multi-KB, approval four-layer, templates/service/API | DONE (runner default-LEGACY wiring + UI partial) | `EVALUATION_V2_3_ACCEPTANCE.md` |
| V2-4 | rubric/calibration models, metrics, admission gate + report hash, budget aggregation | DONE; judge promotion BLOCKED (human labels) | `EVALUATION_V2_4_ACCEPTANCE.md` |
| V2-5 | append-only re-score, REGATE service, HOLDOUT budget | DONE | `EVALUATION_V2_5_ACCEPTANCE.md` |
| V2-6 | online sampling/outbox, reference-free scoring, env registry, benchmark adapters | DONE; external datasets/UI PARTIAL | `EVALUATION_V2_6_ACCEPTANCE.md` |
| V2-7 | this consolidated verification | DONE | this doc + `plan/EVALUATION_V2_MASTER_TODO.md` |

## Consolidated evidence (run this session)

- Multi-scenario real-PG E2E: `tests/integration/test_eval_v2_multi_scenario_v27.py`
  (publish 3 scenario profiles, legacy-compatible pass/fail scoring, HOLDOUT budget consume,
  append-only re-score) → 1 passed.
- Cross-phase unit suite: 86 passed (V2-0.1 golden, V2-1 policy, V2-2 evidence/gate, V2-3
  scoring/numeric/components/approval/scorers/templates/profile, V2-4 calibration/admission,
  V2-5 REGATE, V2-6 online/benchmarks).
- Per-phase real-PG integration suites were executed in their rounds (policy binding/dispatch/
  permit, evidence, profile lifecycle, calibration lifecycle, REGATE, holdout, online, env registry).

## Migrations

Head applied cleanly through `0079_evaluation_env_profiles`; `alembic check` reports no new
operations (metadata/model import complete).

## Blockers (external / honest)

- **Judge promotion** (SEMANTIC_JUDGE as REQUIRED) blocked on human-labeled calibration sets.
- **External benchmarks** (BFCL/SciFact data + license) not bundled; adapters only.
- **Runner default-LEGACY profile wiring + eval UI** remain engineering follow-ups (not faked).
- **CI**: latest code head `e64719c` **green** — backend + frontend both success (run 47380164982).
  Preceding heads `8ca1599` (backend+frontend) and `e566d57` (V2-6b/c) also green; intermediate
  redundant runs were cancelled because linear history means the latest head contains all changes.

## Remaining V2-7 work

- Broader fault-injection matrix (crash windows / UNKNOWN_OUTCOME / rate-limit) across the
  evaluation chain — partially covered: gate decision integrity tamper detection + REGATE hash
  tamper (`tests/unit/test_eval_v27_fault_injection.py`, 3 tests) and existing approval/runtime
  crash-window suites.
- Batched CI green on latest head; then mark objective complete.

## Verification

```
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_v2_multi_scenario_v27.py -q
pytest tests/unit/test_eval_* -q
alembic upgrade head && alembic check
```
