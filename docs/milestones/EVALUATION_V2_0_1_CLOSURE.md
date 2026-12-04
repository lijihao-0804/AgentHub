# Evaluation V2-0.1 Closure Report

- Baseline: `main 886333a` (V2-0). This phase closes the defined legacy items only; it does
  **not** reopen an unbounded repo audit.
- Principle: item-by-item closure with tests; deferred items are recorded, not silently done.

## Task results

| Task | Result | Evidence |
|---|---|---|
| CLOSE-01 scoring_strategy/type validation | **DONE** | `packages/evaluation/validation.py::_validate_knowledge_qa_scoring` now type-checks before set membership (no TypeError). `tests/unit/test_eval_v2_0_1_closeout.py`: list/dict/123/None/UNKNOWN/1.5/True → 422 `EVALUATION_DATASET_INVALID`; EXACT/NORMALIZED accepted. |
| CLOSE-02 gate transitional hash compatibility | **DONE (code+test)** | `packages/evaluation/release_gate.py::_verify_decision_hash` distinguishes three shapes: NULL→legacy formula; `release_gate_v2` pre-FIX-20 (transitional) → legacy formula accepted; current `release_gate_v2` → hash binds method_version; unknown version rejected; real corruption still fails. 5 tests. Historical-DB verification recorded as deployment check (no shared historical DB here). |
| CLOSE-03 golden fixture expansion | **DONE** | Three-level `tests/evaluation/golden/`: `scorer/{knowledge_qa,retrieval,approval,tool,multi_step}.json`, `evaluator_manifest/current_manifest.json`, `experiment_artifacts/{metric_snapshot,comparison,release_gate}.json`. `test_evaluation_golden_suite.py` validates full MetricValue (status/value/sample_count/numerator/denominator/reason/evaluator_version), manifest hash, 3 gate hash shapes + verification, snapshot/comparison body hash. |
| CLOSE-04 unexpected-approval full-chain recovery | **FOLDED → V2-1** | Full chain (Runner→TOOL Case→unexpected approval→Driver→unified Runtime.cancel→Run/Approval/Case→Reconcile) depends on trusted run binding (V2-1b). Acceptance task retained in V2-1. Existing FIX-19 unit/integration coverage kept. |
| CLOSE-05 multi-KB scoring semantics | **DEFER → V2-3** | FIX-17 order-invariant base retained; full SINGLE/COMPONENT/RUNTIME scope redesign belongs to V2-3 (D07). |
| CLOSE-06 numeric normalization boundary | **DEFER → V2-3** | `answer-normalize-v1` frozen; `answer-normalize-v2` + `NUMERIC_TOLERANCE` in V2-3. |
| PLAN-01 trusted identity before PEP | **DONE (plan)** | `EVALUATION_V2_1_IMPLEMENTATION_PLAN.md` §12.1 reorders V2-1b trusted Run Binding before guard/PEP. |
| PLAN-02 policy lifecycle & API | **DONE (plan)** | §12.2 DRAFT→PUBLISHED→REVOKED (append-only revoke), immutable published versions, experiment freeze, live revocation for running experiments, no user-writable evidence/hash. |
| PLAN-03 T16–T25 security tests | **DONE (plan)** | §12.3 adds T16–T25; T16–T21/T24–T25 in V2-1 scope, T22–T23 as fail-safe regression guards for the MOCK/REPLAY step. |

## Golden fixture policy

Golden protects historical contracts, not bugs. A behavior fix must bump the metric/evaluator
version and add a new golden; never rewrite an existing golden to hide a regression.

## Verification (this phase)

```
ruff check .
pytest tests/unit/test_eval_v2_0_1_closeout.py -q      # CLOSE-01/02
pytest tests/unit/test_evaluation_golden_suite.py -q     # CLOSE-03
pytest tests/unit/test_evaluation_golden_fixtures.py -q  # V2-0 legacy golden
```

## Deployment check (not blocking development)

- If a shared/staging DB with FIX-14-era decisions exists, run the three-shape verification
  (NULL / transitional v2 / current v2) against it before deployment. If absent, only the
  code+tests above establish correctness.

## Status

V2-0.1 (bounded tasks) complete: CLOSE-01/02/03 done with tests; PLAN-01/02/03 folded into the
V2-1 plan; CLOSE-04→V2-1, CLOSE-05/06→V2-3. Proceeding to V2-1.
