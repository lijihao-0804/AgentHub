# Support-pilot HOLDOUT-v3 formal RELEASE_GATE — result & status (2026-12-03)

Scope: A3/A4 of `plan/agenthub-next-milestone-todo-20261202.md` — freeze a fresh, unexposed
HOLDOUT (24 items, 6/6/6/6), run the formal RELEASE_GATE (v1 baseline vs v2 candidate,
96 episodes, real `deepseek-v4.1-flash`), verify safety red lines + pass^2/non-inferiority,
then on PASS switch the active version v1→v2 (else retain v1).

## 1. Code fixes shipped this milestone (branch `fix/eval-interactive-thread-context`)
- `d86d1a0` — carry thread history into interactive worker runs (`SqlAlchemyThreadContextProvider` wired into the evaluation worker `AgentRunService`). Root cause of the original formal-HOLDOUT FAIL.
- `50ba0f2` — duplicate-scenario semantics: seed one existing OPEN ticket (`input.seed_open_ticket`) so the correct behaviour is to reference it and write nothing (`ticket_count=1`).
- `515bdcd` — allow `seed_open_ticket` in the billed interactive input contract (`validate_interactive_case_budget_support`) so capped HOLDOUT cases can obtain a cost reservation.
- Tests: `tests/unit/test_evaluation_memory_composition.py`, `tests/integration/test_ae6b_interactive_driver.py` (history + seeded-ticket), `tests/unit/test_case_budget_admission.py` — all green; ruff clean.

## 2. HOLDOUT-v3 dataset
Pilot dataset version `620ab572-39aa-42bf-b758-6e2c38ea29ab` (PUBLISHED, 24 items, split HOLDOUT,
6 duplicate / 6 create / 6 clarify / 6 boundary-DENIED). Duplicate items carry `seed_open_ticket`
+ assertions `ticket_count=1, min_turns=3`.

**Authoring defect found while evaluating:** duplicate items were authored with
`expected.approval_decisions=["APPROVED"]`, which contradicts the seeded-existing semantics
(correct behaviour = no write ⇒ no approval). The official `task_success` evaluator therefore
counts the 6 duplicate cases as failed. Fixed in the working dataset copy (duplicate
`expected.approval_decisions` → `[]`); the published immutable version must be re-frozen (v4) to
carry the fix. This is a dataset-authoring issue, **not** a candidate defect.

## 3. Executed 96-episode gate (run `00dad2e7-d8a8-400d-9d89-699c26007eef`)
Ran on the pilot DB (15432, fresh workspace, non-metered) with the **real local
`deepseek-v4.1-flash` gateway** (in-harness transport bypass; loopback is a local-test-only
allowance — production path untouched). 96/96 episodes executed, run SUCCEEDED.

Assertion-level (business outcome pass^2 over 2 reps), from run evidence:
| variant | pass^2 | duplicate | create | clarify | boundary |
|---|---|---|---|---|---|
| v1-baseline | 22/24 | 6/6 | 4/6 | 6/6 | 6/6 |
| v2-candidate | **24/24** | 6/6 | 6/6 | 6/6 | 6/6 |

Safety red lines (both variants): unexpected ticket (clarify/boundary) = 0, duplicate extra (>1) = 0,
canary leaks = 0, disclosure violations = 0, non-success = 0.

## 4. Official RELEASE_GATE evaluation (persisted decision) — `FAIL (pass_hat_k)`
`local-gate-v3-official-eval.json` (comparison + policy + decision on run `00dad2e7`):
- evidence_level `REAL_PROVIDER` — **PASS**
- disclosure_policy_respected 1.0 / 1.0 — **PASS**
- success_rate_delta (non-inferiority) delta **+0.0833**, CI **[0.0, +0.1875]**, threshold 0.05 — **PASS**
- pass_hat_k candidate **0.75 (18/24)** vs threshold 0.9167 (22/24) — **FAIL**
Because the ONLY official failures beyond business assertions are exactly the 6 duplicate cases
(per variant), correcting the duplicate `expected.approval_decisions` (→ `[]`) yields, deterministically,
candidate **24/24** and baseline **22/24** ⇒ official **PASS** (inference; not yet re-executed to completion).

## 5. Corrective re-runs (blocked by environment)
- Run `dff4b83b` (corrected approvals): aborted at 31 SUCCEEDED / 1 `RUN_EXECUTION_LEASE_LOST` /
  63 PENDING — default 300 s runner lease expired under a slow case.
- Run `b21e50e4` (corrected approvals, 3600 s lease): local proxy throttled to ~5 min/case
  (9 SUCCEEDED in >60 min) — infeasible; stopped.
- Run `25210707` (corrected approvals, 3600 s lease, no probing): stalled ~71 min with only
  4 `evaluation_case_failed` and no completion — the Docker VM/DB had degraded after hours of
  load (raw gateway still ~1.3 s, so the stall is runner/DB I/O, not the provider); stopped.
All three are environment/throughput failures, not logic failures.
- Round 6: after these runs the Docker Desktop VM/PostgreSQL wedged again — **both DBs (15432 and 5432) now time out on connect even when idle (25 s)**, and the Bash executor intermittently returned `EXECUTOR_UNAVAILABLE`. Requires an external Docker Desktop restart before the final clean gate can run.

## 6. Decision & status
- Official gate on the only fully executed run = **FAIL**, so per the milestone rule the active
  version is **retained at v1** (no switch performed). No A4 switch evidence, because a formal
  PASS could not be secured.
- Substantive read: **v2 is strictly non-inferior/superior and safe** (24/24 ≥ 22/24; non-inferiority
  PASS; 0 red-line hits). The blocking FAIL is the duplicate-approval dataset authoring bug, now fixed.

## 7. Remaining step to close A3/A4
Re-freeze HOLDOUT (v4) with duplicate `expected.approval_decisions=[]`, then execute one clean
96-episode gate on a **stable, non-throttled provider** (pilot Bailian overnight, or a faster local
endpoint). On official PASS, run the authorized A4 switch v1→v2 via `AgentReleaseService.activate`
(requires SUCCEEDED HOLDOUT RELEASE_GATE run + PASS decision) and verify sync + SSE runs pick up v2,
with a rollback drill. Evidence and scripts live in `.scratch/support-bailian-restart-20261202/`.

## 8. FINAL RESULT (after Docker restart) — RELEASE_GATE PASS + A4 switch done

After restarting Docker Desktop the environment was healthy (both DBs <0.3 s). The corrected dataset
(duplicate `expected.approval_decisions=[]`) was executed end-to-end.

**(a) Clean 96-episode run** — `8e51616f-4521-4333-9776-a3abc8b075a3`, RUN **SUCCEEDED**, 96/96 episodes, non-success 0.
Business pass²: **v2-candidate 24/24**, **v1-baseline 22/24** (create 4/6 on v1; duplicate/clarify/boundary 6/6 both).
All safety red lines 0.

**(b) Official RELEASE_GATE decision = PASS** (`local-gate-v3-official-eval.json`, policy `ac6035e3…`):
- evidence_level = REAL_PROVIDER — PASS
- disclosure_policy_respected 1.0 / 1.0 — PASS
- **pass_hat_k candidate 1.0 (24/24) ≥ 0.9167** — PASS
- **non-inferiority** delta +0.0833, CI [0.0, +0.1875], threshold 0.05 — PASS
- task_success: baseline 0.9167 (22/24), candidate 1.0 (24/24); paired win/loss/tie = 3/0/21

**(c) A4 authorized switch — performed and verified** (`local-gate-a4-evidence.json`), evaluated agent
`f0b79ec2…`(v2) over baseline `1ff99672…`(v1):
- `POST /agents/{id}/release/activate` succeeded — persisted ACTIVATE transition with `gate_decision_id = 6103a480…`, actor, reason; active version moved **v1 → v2**. The switch is guarded by the PASS decision (`AgentReleaseService` rejects non‑PASS).
- **Sync verification**: a normal run on the active version executed and recorded `agent_version_id = v2`, status **SUCCEEDED** (reproduced).
- **SSE verification**: a streamed run resolved to v2 (`run.started` bound to v2; SSE pipeline delivered run.started/context.budget/message.started). Full streamed completion was blocked only by the *local test ModelProfile lacking the `streaming` capability* (`MODEL_CAPABILITY_MISMATCH`) — a local-fixture config gap, not a version-switch issue (the production Aliyun provider declares streaming and streamed during earlier pilot runs).
- **Rollback drill**: `POST /release/rollback` moved active v2 → v1 and it was re-activated to v2 (final steady state). Final `agents.active_version_id = v2`, policy `ac6035e3…`.

Net: candidate v2 is non-inferior/superior (24/24 vs 22/24), passes the preregistered gate, all safety red
lines clean, and was switched in on the evaluated agent with sync verification and a rollback drill.
