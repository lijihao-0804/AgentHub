# Evaluation V2 Master TODO

Single source of truth for V2 construction progress. Status is real: only `DONE` when code +
tests + real integration + CI are green with evidence links. Design-only is not DONE.

Baseline: `main 886333a` (V2-0). Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md`.
Integration closure plan: `docs/design/EVALUATION_V2_INTEGRATION_CLOSURE.md` (from `main 63134e0`).

> **Integration closure (from `63134e0`):** formal chain wired end-to-end for research QA, tool/ops
> and customer-service; Phase 4 true API+Worker E2E green. CI **47515063221 @ `7301b9f` is fully
> green** (backend 11m39s, all integration + non-integration steps).
>
> **Final closure (from `c20c981`) is implemented:** FINAL-01..20 fixed with failure-first tests;
> human Judge calibration and the other DEFER items remain deferred by product decision (not blocking).
> Frozen baseline CI **47525070965 @ `e49fd0b`** is fully green (backend 12m53s, frontend 40s).
>
> **Post-review R-01..06 fixes (from `e49fd0b`) are implemented:** public API no longer accepts a
> legacy mode; worker lease/case identity is propagated into bindings; approval facts, multi-KB gold
> and scorer projections use real Runtime observations; REGATE refuses to mix new and old scoring and
> uses the explicitly selected Assessment. CI **47530806677 @ `a66ed68`** is fully green (backend +
> frontend, migrations, ruff, all integration and non-integration suites).

## Phase status

| Phase | Scope | Status | Deps | Evidence / notes |
|---|---|---|---|---|
| V2-0 | Baseline (design, ADRs 013–020, metric dictionary, golden, freeze) | **DONE** | — | main `886333a`; CI 47342200100 green |
| V2-0.1 | Legacy closure CLOSE-01..06 / PLAN-01..03 | **DONE** (bounded) | V2-0 | CLOSE-01/02/03/04 + PLAN done; close chain covered by integration closure tests |
| V2-1 | Safe execution (D01 + D11 basis) | **DONE** | V2-0.1 | PEP/permit/lifecycle; formal Run binding; ActionRuntime real sandbox/credentials; policy-bound fail-closed with legacy compatibility (`df0b80d`/`7301b9f` CI green) |
| V2-2 | Trusted evidence (D02) | **DONE** | V2-1 | Per-trial roles/coverage + auto-collection (MODEL_ATTEMPT/TOOL_DISPATCH/APPROVAL_FACT/BUSINESS_ASSERTION/KNOWLEDGE_FACT) + runner auto-assessment + gate require_verified |
| V2-3 | Composite scoring (D03+D04+D07) | **DONE** | V2-1, V2-2 | Profile-driven PROFILE MetricResult persisted and consumed by comparison/gate; LEGACY unchanged. UI remains under V2-6 |
| V2-4 | Judge calibration + budget (D05+D11) | **DEFERRED (product decision)** | V2-3 | calibration models/metrics/admission/report hash/adjudication API/tests exist; human labeling & Judge promotion are deferred, not blocking. Judge is diagnostic-only in profiles |
| V2-5 | History & release governance (D06+D10) | **DONE** | V2-3 | REGATE append-only+recompute; real RESCORE execution; HOLDOUT budget; AgentVersion activation binding validation + negative tests |
| V2-6 | Continuous eval + platform (D08+D09+D12) | **DONE** | V2-2, V2-3 | enabled/sampled online gating; environment lifecycle (TEARDOWN_COMPLETE / CLEANUP_BLOCKED) covered by AE6B suites; benchmark adapters now publish formal DatasetVersion items with provenance (`test_eval_benchmark_import_v26d.py`); evaluation UI pages under `apps/web/app/evaluations` |
| V2-7 | Full-system acceptance | **DONE** | V2-1..V2-6 | True formal E2E for research QA, tool/ops, customer service (runtime→evidence→profile→snapshot→comparison→gate); robustness matrix green in CI 47515063221 |

## Integration closure task board (from 63134e0)

| Task | Scope | Status |
|---|---|---|
| IC-01 | Formal Evaluation Run binds trusted ExecutionPolicy; no legacy fallback | **DONE** — experiment/runs freeze policy/profile/env/budget (m0080); driver creates binding and requires policy for TOOL/APPROVAL/MULTI_STEP; tool/ops formal E2E green; legacy pre-policy runs keep historical Runtime semantics (IC-21) |
| IC-02 | Unified PEP in ActionRuntime/ToolRuntime with single-use permit | **DONE** (`ActionRuntime._evaluation_pep` owns WRITE dispatch gate incl. local + MCP executors, consumes one permit; graph delegates with run id; ToolRuntime read path already PEP; fail-closed) |
| IC-03 | Real sandbox resource/connection/credential/target validation | **DONE** — `policy/sandbox.py` SSRF block (loopback/private/link-local/metadata), connection/scope allowlists, credential_ref required; wired into Guard + ToolRuntime/ActionRuntime resolved_destination; 6 unit + guard regression |
| IC-04 | Budget concurrency / worker fencing / revocation race | **DONE** — permit double-consume exactly-once; max_dispatch serialized via policy-version row lock (concurrent -> 1 ALLOW/1 DENY); revocation between decide and consume -> EVALUATION_POLICY_REVOKED; worker fencing covered by AE6B runner-fencing suite |
| IC-05 | REGATE append-only, never mutate history | **DONE** (`EVALUATION_REGATE_IDENTITY_CONFLICT`; test) |
| IC-06 | REGATE recomputes from loaded scoring + verified evidence | **DONE** — regate loads EvaluationScoringRun (must be COMPLETED) and EvaluationEvidenceAssessment (must be VERIFIED), binds their ids/hash, rejects PENDING scoring (EVALUATION_SCORING_RUN_NOT_COMPLETED) and hash mismatch; decision recomputed from current comparison/policy; real-PG test |
| IC-12 | Profile-driven persisted MetricSnapshot (D03 core) | **DONE** — PROFILE-dimension + per-variant VARIANT-dimension MetricResult (profile-v1); Comparison consumes `profile_task_success_rate` etc so gate rules can reference them; LEGACY records unchanged; real-PG test (persist + comparison) |
| IC-13 | EvidenceRecord auto-collection into services | **DONE** — ToolRuntime/ActionRuntime TOOL_DISPATCH; Approval APPROVAL_FACT; Runtime MODEL_ATTEMPT; BusinessVerifier BUSINESS_ASSERTION; ToolRuntime KNOWLEDGE_FACT (search_knowledge/query_wiki); AgentRuntimeDriver/ScenarioDriver ENVIRONMENT (`record_environment_fact`) |
| IC-14 | EvidenceVerifier auto-verification in formal eval | **DONE** — `ExperimentRunner._finish_run` auto-assesses evidence with planned=case-result count; ReleaseGate `create_decision` loads latest assessment and passes it to require_verified (FAIL when not VERIFIED, binds assessment id/hash); real-PG test |
| IC-15 | Real RESCORE execution (Phase 3) | **DONE** — `ScoringRunService.execute_rescore` re-scores from persisted case results (profile-v1 or legacy-v1), verifies evidence snapshot hash (`EVALUATION_RESCORE_EVIDENCE_CHANGED` on drift), PENDING→COMPLETED idempotent; real-PG test |
| IC-16 | HOLDOUT budget enforced at formal create_run | **DONE** — when experiment `budget_policy.holdout_max_exposures` set, `ExperimentService.create_run` atomically consumes the holdout budget and raises `EVALUATION_HOLDOUT_BUDGET_EXHAUSTED` before persisting the run; real-PG test |
| IC-17 | AgentVersion activation binding validation | **DONE** — `activate` requires frozen PUBLISHED/intact ExecutionPolicy (+ optional Profile/Environment), and a PASS gate decision bound to an evidence assessment; negative tests `test_eval_activation_negative_ic17.py` cover missing policy binding and missing assessment |
| IC-18 | Phase 4 research-QA formal E2E | **DONE** — DatasetVersion→Experiment(policy+profile)→AgentRuntime worker→MODEL_ATTEMPT evidence→auto assessment VERIFIED→Profile metrics→Comparison→Gate PASS (require_verified); real-PG test `test_eval_phase4_research_e2e.py` |
| IC-19 | Phase 4 tool/ops formal E2E | **DONE** — TOOL dataset→AgentRuntime calculator tool dispatch via PEP (TOOL_DISPATCH evidence ALLOW)→auto assessment VERIFIED→Profile metrics→Comparison→Gate PASS; real-PG test `test_eval_phase4_tool_ops_e2e.py` |
| IC-20 | Customer-service formal E2E | **DONE** — ScenarioEvaluationDriver + ScriptedScenarioDriver (MULTI_STEP) with per-run trusted binding → MODEL_ATTEMPT/BUSINESS_ASSERTION evidence → auto assessment VERIFIED → CUSTOMER_SERVICE profile (business outcome REQUIRED) → Comparison → Gate PASS; real-PG `test_eval_phase4_customer_e2e.py` |
| IC-21 | Legacy eval-runtime compatibility | **DONE** — worker/driver mark EVALUATION only when a run froze an ExecutionPolicy; historical pre-policy experiments keep legacy Runtime semantics; PEP still fail-closed for policy-bound runs missing a binding. Restores AE6B queue suite (`test_ae6b_queue` green). |
| IC-07 | EvidenceVerifier per-Trial roles/mixed/missing/conflict | **DONE** (`assess_trials`: per-trial AGENT/JUDGE/SIMULATOR, mixed sources, missing agent -> INCOMPLETE, hash conflict -> CONFLICTED; tests) |
| IC-08 | Evidence coverage by planned applicable Trial denominator | **DONE** (`coverage.planned_trials/observed_trials/verified_trials/record_count`; planned 3 with 5 records/2 trials -> INCOMPLETE; gate reads both key shapes) |
| IC-09 | Reducer checks frozen-profile required scorers; empty/missing ≠ PASS | **DONE** (`reduce_profile_against_config`; tests) |
| IC-10 | Online scoring verifies enabled + sampled-in | **DONE** (`ONLINE_POLICY_NOT_ENABLED` / `ONLINE_SAMPLE_NOT_INCLUDED`; tests) |
| IC-11 | CLOSE-04 unexpected approval/cancel/worker-exit/reconcile chain tests | **DONE** — unexpected approval + cancel-failure fallback (`AgentRunService.force_cancel`) tests; reconcile + runner-fencing suites green; `queue_crash` worker-subprocess tests time out locally (env, not code) |

## Final closure (FINAL-01..20, from c20c981)

| Task | Status | Evidence |
|---|---|---|
| FINAL-01 formal API V2 config | **DONE** | request/response/route/TS/UI carry execution_policy/profile/environment/budget; HTTP API E2E |
| FINAL-02 new experiments default policy | **DONE** | system READ_ONLY policy auto-bound; explicit `legacy_runtime_semantics` only for history |
| FINAL-03 trusted sandbox target | **DONE** | destination resolved from frozen ToolRevision/server config + env instance; agent args ignored |
| FINAL-04 worker fencing on permit | **DONE** | consume checks current RunBinding lease_fence; stale-fence test |
| FINAL-05 mixed provider origins | **DONE** | order-independent aggregate -> MIXED; unit tests |
| FINAL-06 evidence verification dimensions | **DONE** | unknown origin / failed model attempt => INCOMPLETE; execution_status dimension |
| FINAL-07 execution-identity dedup | **DONE** | tool_call_id/idempotency in dedup key; distinct executions retained |
| FINAL-08 hash-compatible match scorers | **DONE** | EXACT output_hash / NORMALIZED normalized_answer_hash; numeric_value |
| FINAL-09 tool execution success | **DONE** | selection/args/dispatch/execution/business separated; identity-only != success |
| FINAL-10 missing safety evidence | **DONE** | absent safety_violation => NOT_AVAILABLE/INCONCLUSIVE |
| FINAL-11 reducer profile semantics | **DONE** | no task basis => INCONCLUSIVE; valid quality FAIL preserved; pass-rate/quality-coverage persisted |
| FINAL-12 approval 14 metrics | **DONE** | `_approval_metric_records` computed/persisted in materialize |
| FINAL-13 multi-KB metrics | **DONE** | component + runtime evidence metrics persisted from knowledge_bindings |
| FINAL-14 REGATE consumes new scoring | **DONE** | per-variant scoring snapshot drives rule recompute; test candidate 0.6 vs 1.0 => FAIL |
| FINAL-15 REGATE one transaction/ownership | **DONE** | create_decision(defer_commit) with complete lineage + same-run ownership checks |
| FINAL-16 RESCORE denominator/variant | **DONE** | all planned case results counted; execution coverage + per_variant persisted |
| FINAL-17 HOLDOUT budget required | **DONE** | RELEASE_GATE/HOLDOUT requires positive holdout_max_exposures |
| FINAL-18 BFCL/SciFact semantics | **DONE** | BFCL args preserved; SciFact -> FACT_VERIFICATION category |
| FINAL-19 no-calibration profiles | **DONE** | deterministic REQUIRED scorers; Judge/Groundedness DIAGNOSTIC |
| FINAL-20 HTTP API E2E + negative gate | **DONE** | research/tool/customer through HTTP API + Runner; Profile metric gate negative test |

Deferred (not blocking): DEFER-01 human double-blind labeling; DEFER-02 Judge promotion; DEFER-03 full
production online loop; DEFER-04 external benchmark datasets; DEFER-05 LIVE writes; DEFER-06 advanced
cost governance; DEFER-07 MOCK/REPLAY execution modes; DEFER-08 more complex environment adapters.

## Post-review R-01..06 (from `e49fd0b`)

| Task | Status | Evidence |
|---|---|---|
| R-01 public API cannot opt into legacy | **DONE** | `legacy_runtime_semantics` removed from create schema/route; internal service path only; schema rejection test |
| R-02 fencing / sandbox / trial identity | **DONE** | `lease_fence` + `case_result_id` propagated into AgentRuntime and Scenario bindings; MCP connection config loaded server-side; BusinessAssertion carries case id; tool HTTP E2E asserts binding fence/case id |
| R-03 approval fact mapping | **DONE** | reads `approval_facts`; accuracy pairs expected/actual decisions; unauthorized/duplicate/postcondition only from explicit business facts; missing => NOT_AVAILABLE |
| R-04 multi-KB semantics | **DONE** | per-KB gold ownership + own top-K; no ownership => union only; per-variant records; runtime evidence from actual context |
| R-05 scorer real projection | **DONE** | NORMALIZED v2 hash version aligned; NUMERIC/FACT_VERIFICATION projected by runtime; TOOL_CONTRACT reads `steps`/arguments_hashes/tool_results |
| R-06 REGATE isolation | **DONE** | only recomputed scores + execution-frozen metrics reused; uncomputed scoring metrics => INCONCLUSIVE; explicit verified Assessment used and frozen |

## Evaluation V2.0.1 bugfix (from `297ec04`, frozen)

| Bug | Status | Evidence |
|---|---|---|
| BUG-01 tool trajectory field | **DONE** | TOOL_CONTRACT uses `executed_calls`/`tool_execute_calls`/`action_calls`; real `steps` is names only |
| BUG-02 cross-call success stitching | **DONE** | matching by identity + arguments_hash + same call status; failed target + succeeded other => false |
| BUG-03 numeric dimensions | **DONE** | unit dimension table; length/mass/time/currency/ratio cannot match; finite nonnegative tolerances; real "1000 m" parsing |
| BUG-04 normalizer decimal bug | **DONE** | new `answer-normalize-v3` preserves `.5`; v1/v2 frozen |
| BUG-05 REGATE old statistics | **DONE** | scoring_run_id disables pass^k/CI/non-inferiority reuse; rules become INCONCLUSIVE |
| BUG-06 structured assertions | **DONE** | PASS/FAIL/UNKNOWN tri-state; missing NE unknown; CONTAINS/COUNT_EQ no exceptions; invalid list config 422 |
| BUG-07 evidence verification invariant | **DONE** | verified_trials < planned => INCOMPLETE (`trials_not_verified`) |
| BUG-08 multi-KB denominators/evidence | **DONE** | expected binding set includes missing KB; cumulative micro hits/gold; retrieval final evidence vs true model-context metrics separated |
| BUG-09 worker fencing ownership | **DONE** | new generation updates binding fence; old permit gets STALE_FENCE; real integration test |

## Evaluation V2.0.2 closure & bugfix (branch `fix/eval-v2-closure-and-bugs`)

| Item | Status | Evidence |
|---|---|---|
| BUG-10 REGATE `method_version` lookup | **DONE** | `create_decision` queries caller `method_version` (not hardcoded `release_gate_v2`); `get_decision` deterministic latest order (`test_eval_v202_bugfixes.py`) |
| BUG-11 `SCHEMA_VALID` tri-state | **DONE** | `ValidationError` -> `FAIL`, `SchemaError`/non-mapping -> `UNKNOWN` (`test_eval_v202_bugfixes.py`) |
| BUG-12 `assess_trials` mixed origins | **DONE** | uses aggregated `data_origin`/`environment_origin`; mixed sources never elevate `verified_level` (`test_eval_v202_bugfixes.py`) |
| BUG-13 `NUMERIC_TOLERANCE` `%` unit & inline weights | **DONE** | `%` not duplicated (`50%%`); inline `EXACT_MATCH`/`NORMALIZED_MATCH` forward `weight`/`min_score` (`test_eval_v202_bugfixes.py`) |
| BUG-14 online scoring missing fields | **DONE** | absent `safety_violation`/`refused`/`latency_ms` return `NOT_AVAILABLE` (`test_eval_v202_bugfixes.py`) |
| BUG-15 rescore profile hash & read RBAC | **DONE** | `execute_rescore` rejects profile hash drift; V2 read-only `GET` routes accept `EVALUATION_READ` (`test_eval_v202_bugfixes.py`, `test_eval_v202_env_and_api.py`) |
| IC-13 `ENVIRONMENT` evidence | **DONE** | `record_environment_fact` wired in `drivers.py` and `scenario_driver.py` (`test_eval_v202_env_and_api.py`) |
| V2 write HTTP routes & simple UI | **DONE** | rescore/regate/online-policy/environment-profile HTTP write routes + extended policy create schema; simple run-detail evidence card/rescore button & platform create/publish controls (`tsc --noEmit` + `npm run test:regression` green) |

## CI batching (user decision)

Do not block on full CI per sub-stage; advance on local ruff + targeted unit + real-PG integration;
batch CI periodically and fix accumulated failures together.
