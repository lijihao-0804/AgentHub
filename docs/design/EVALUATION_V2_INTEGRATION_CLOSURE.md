# Evaluation V2 Integration Closure Plan (from main 63134e0)

Status vocabulary: **DONE** = formal chain wired + integration tests green; **PARTIAL** = some
formal wiring; **COMPONENT_READY** = models/service/unit tests exist but NOT wired into formal
ExperimentRunner / Runtime / MetricsSnapshot / Release Gate.

## Audit findings (must fix; component tests ≠ delivery)

1. Formal Evaluation Run does not create a trusted ExecutionPolicy binding; ToolRuntime/graph
   fall back to legacy governance on `EVALUATION_BINDING_MISSING`. → must fail closed + bind at
   run preparation.
2. PEP is duplicated/partial (ToolRuntime read path + graph action path) and does not consume a
   single-use permit in all paths.
3. Sandbox resource/connection/credential/target validation is not wired to real executors.
4. Budget reservation concurrency, worker fencing, revocation race not proven.
5. REGATE may return/reuse an existing decision and mutate its lineage fields (not append-only).
6. REGATE may attach a new hash to an old conclusion instead of recomputing from loaded scoring +
   verified evidence.
7. EvidenceVerifier not aggregated per Trial with explicit AGENT/JUDGE/SIMULATOR roles and mixed
   source / missing / conflict handling.
8. Evidence coverage uses record count, not applicable planned-trial denominator.
9. Reducer only iterates supplied outcomes: missing/frozen-profile required scorers can still PASS.
10. Online scoring does not verify policy enabled state + sampling hit before scoring.
11. CLOSE-04 unexpected approval / cancel failure / worker exit / reconcile chain tests missing.

## Phase status after this closure begins

| Area | Current | Target |
|---|---|---|
| ExecutionPolicy binding + PEP fail-closed | PARTIAL (component) | DONE |
| Sandbox real resources | COMPONENT_READY | DONE |
| Budget/fencing/revocation | COMPONENT_READY | DONE |
| REGATE append-only + recompute | PARTIAL (mutable path) | DONE |
| Evidence per-trial verifier/coverage | COMPONENT_READY | DONE |
| Reducer frozen-profile completeness | PARTIAL | DONE |
| Online enabled+sampled gating | PARTIAL | DONE |
| Profile→MetricSnapshot persisted scoring | COMPONENT_READY (hook only) | DONE |
| Experiment/Finalize/Manifest freeze of policy/profile/env/budget | NOT STARTED | DONE |
| True system E2E (research QA / customer service / tool-ops) | PARTIAL (multi-component) | DONE |

## Rules

- Failure-first tests per fix; incremental commits; batch CI.
- Historical LEGACY scoring stays unchanged; new scoring semantics versioned.
- External blockers (human labels, benchmark datasets) block only reality acceptance, not code.
