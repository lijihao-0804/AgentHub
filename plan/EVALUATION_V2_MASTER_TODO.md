# Evaluation V2 Master TODO

Single source of truth for V2 construction progress. Status is real: only `DONE` when code +
tests + real integration + CI are green with evidence links. Design-only is not DONE.

Baseline: `main 886333a` (V2-0). Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md`.
Plan: `docs/design/EVALUATION_V2_1_IMPLEMENTATION_PLAN.md` (+ §12 PLAN revisions).

## Phase status

| Phase | Scope | Status | Deps | Evidence / notes |
|---|---|---|---|---|
| V2-0 | Baseline (design, ADRs 013–020, metric dictionary, golden, freeze) | **DONE** | — | main `886333a`; CI 47342200100 green |
| V2-0.1 | Legacy closure CLOSE-01..06 / PLAN-01..03 | **DONE** (bounded) | V2-0 | CLOSE-01/02/03 + PLAN-01/02/03 done; CLOSE-04→V2-1, CLOSE-05/06→V2-3; `docs/milestones/EVALUATION_V2_0_1_CLOSURE.md` |
| V2-1 | Safe execution (D01 + D11 basis) | **DONE** (code; CI batched) | V2-0.1 | V2-1a–h DONE (model/binding/guard/PEP/MCP/SANDBOX/permit/policy API). Next V2-2 evidence |
| V2-2 | Trusted evidence (D02) | **DONE** (code; CI batched) | V2-1 | V2-2a/e/f/g/h DONE (records+assessments m0072, verifier, service, gate require_verified, read-only API). Gate fixed-assessment binding at decision time → V2-5 |
| V2-3 | Composite scoring (D03+D04+D07) | **DONE** (code; UI partial) | V2-1, V2-2 | a/c/d/e/f/g/h + templates/service/API/legacy adapter + non-persisted runner hook DONE; UI next |
| V2-4 | Judge calibration + budget (D05+D11) | **IN PROGRESS** | V2-3 | V2-4a/c/e/f DONE (models m0074, metrics, admission gate+report_hash); budget aggregation PARTIAL; human-label calibration + judge-into-profile BLOCKED (external) |
| V2-5 | History & release governance (D06+D10) | **DONE** (code; CI batched) | V2-3 | V2-5a/b/c DONE (re-score m0075, REGATE service m0077, holdout budget m0076). Pre-registration/ACL UI next; then V2-6 |
| V2-6 | Continuous eval + platform (D08+D09+D12) | **DONE** (code; datasets external) | V2-2, V2-3 | a/b/c/d/e DONE: online+outbox, env registry, benchmark adapters, read-only API+page. External datasets/human labels are recorded blockers |
| V2-7 | Full-system acceptance | **DONE** (CI green; external blockers recorded) | V2-1..V2-6 | E2E + full-unit + fault tests DONE; CI green on `e64719c` (backend+frontend); external blockers: human labels, benchmark datasets |

## V2-0.1 task board

| Task | Scope | Status | Evidence |
|---|---|---|---|
| CLOSE-01 | scoring_strategy / type validation → 422 (list/dict/int/None/UNKNOWN) | **DONE** | `tests/unit/test_eval_v2_0_1_closeout.py` (param 7 bad/2 good) |
| CLOSE-02 | gate transitional hash compatibility (NULL/transitional-v2/current-v2/unknown) | **DONE** (code+test) | `release_gate._verify_decision_hash`; 5 tests; historical-DB check = deployment item |
| CLOSE-03 | three-level golden (scorer/manifest/artifacts) full MetricValue + gates | **DONE** | `tests/evaluation/golden/**` + `test_evaluation_golden_suite.py` |
| CLOSE-04 | unexpected-approval full-chain recovery (Runner→cancel→reconcile) | FOLDED → V2-1 | requires trusted binding; acceptance task retained |
| CLOSE-05 | multi-KB scoring semantics | DEFER → V2-3 | FIX-17 base kept |
| CLOSE-06 | numeric normalization boundary (`answer-normalize-v2`, NUMERIC_TOLERANCE) | DEFER → V2-3 | v1 frozen |
| PLAN-01 | trusted identity before PEP (reordered sub-stages) | **DONE** (plan §12.1) | plan doc updated |
| PLAN-02 | policy lifecycle DRAFT→PUBLISHED→REVOKED + API | **DONE** (plan §12.2) | plan doc updated |
| PLAN-03 | security tests T16–T25 | **DONE** (plan §12.3) | plan doc updated |

## Open external / deployment items

- CLOSE-02: if a shared historical DB exists, run the 3-shape verification against it before
  deployment (no historical DB in this environment). Not blocking development.
- LIVE mode remains disabled (product default). External sandbox accounts / human labels /
  real provider budget are recorded per phase when they block a specific task.

## Update rule

Every phase entry records: status, deps, code path, commit SHA, test evidence, CI link,
known limitations. Do not weaken/skip tests or fake results to keep green.

## CI batching (user decision 2026-12-04)

Do not block each sub-stage on a full CI run. Advance when local `ruff` + targeted unit +
real-PG integration pass; batch GitHub CI verification periodically (one run covering several
sub-stages) and fix any accumulated failures together.
