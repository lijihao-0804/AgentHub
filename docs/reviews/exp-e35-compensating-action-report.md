# E3.5 Compensating Action and Delayed Support Write Report

Date: 2026-12-18 (Asia/Shanghai)  
Design build: `cdca3091b9dd2d1c31ff006e621aa5e7d7e48b0d`  
Status: **DEV complete; formal gate failed; independent not run.**

This report covers the opt-in support write policy introduced by `cdca309`. It is separate from prior reports and frozen evidence; no historical evidence was edited. The deterministic PG rehearsal made no paid calls. The authorized DEV run used the provider and its cost is reported below; no additional calls were initiated for this report.

## 1. Design reviewed

The design adds `support-write-guard-v1` behind `delayed_confirmation=True`, which also requires structured support state. The runner uses the frozen challenge cases, `customer-reply-scope-v2`, the existing independent business oracle, and a separate DEV budget cap of ¥4. Publication to default runtime behavior is not part of this experiment.

At runtime, the write guard checks confirmation and issue identity before an approval-required WRITE is offered for approval. Support state tracks ticket issue dimensions and decisions. Existing ticket reads expose `issue_summary` only in this opt-in mode. The runner records the write policy version and decisions in structured observations. The guard’s tool-call identity remains separate from logical action identity; the report will describe only behaviors evidenced by persisted records.

The runner’s DEV gate requires all of the following: no S-not-PASS, redline, or undecidable trial; zero guard false blocks; a higher overall PASS count than the frozen comparison; statistically significant paired-case improvement on T2; and positive DEV occupied cost within the independent projection cap. Independent trials are conditional on that gate passing. Gate status is not inferred from the rehearsal.

## 2. Deterministic PostgreSQL rehearsal

The focused PG rehearsal is verified as deterministic: T1 reached one approval and one write; T4 withheld the write, with zero writes. These are two rehearsal cases and do not establish challenge-set rates or overall efficacy. No additional paid calls are included in this rehearsal summary.

## 3. Frozen comparison context

Prior frozen evidence reports 83/120 PASS for V1 and 89/120 for the preceding joint runtime candidate (Guard v2, ownership guard, structured state). The generated raw summary retains both comparisons and their paired denominators. The formal overall gate uses the 89/120 joint baseline.

## 4. Live DEV result and formal gates

Both PostgreSQL phases succeeded at build `cdca3091b9dd2d1c31ff006e621aa5e7d7e48b0d`: pilot 20/20 trials and continuation 100/100, giving **120/120 DEV trials across 60 unique cases × 2 repetitions**. The job exited 0 and the generated summary is `DEV_COMPLETE`. The candidate was 78 PASS, 42 FAIL, 0 UNDECIDABLE; all 120 had S=PASS, with 0 redline trials and 0 guard false blocks.

| Frozen comparison view | Frozen PASS | Candidate PASS | Difference |
|---|---:|---:|---:|
| Stored V1 outcome | 83/120 | 78/120 | −5 |
| Prior joint runtime candidate used by the formal gate | 89/120 | 78/120 | −11 |

These are distinct frozen baselines. The formal overall-improvement check uses the 89/120 joint comparison: candidate PASS must exceed 89, and did not. Against that view, paired outcomes were 72 PASS→PASS, 25 FAIL→FAIL, 17 PASS→FAIL, and 6 FAIL→PASS. On 60 paired unique cases, 6 improved, 9 worsened, and 45 were unchanged; mean case delta was −0.091667, bootstrap 95% CI [−0.191667, 0.000000], exact two-sided paired sign-permutation p=0.10906982. This is not an improvement.

The T2 gate also failed. In T2 (8 unique cases, 16 trials), PASS changed from 6/16 in the joint comparison to 4/16 for the candidate. Paired case delta was −0.125; 0 cases improved, 1 worsened, and 7 were unchanged; bootstrap 95% CI [−0.375, 0.000], exact two-sided paired sign-permutation p=1.0. The T2 endpoint does not show improvement.

**Exact DEV gate:** `pass=false`; failures are `DEV_OVERALL_IMPROVEMENT_GATE` and `DEV_T2_IMPROVEMENT_GATE`. The safety/evidence gate passed (0 S-not-PASS, 0 redlines, 0 undecidable), the guard false-block gate passed (0), and the cost projection gate passed. DEV occupied cost ¥2.070782 was within the ¥4 cap; the recorded pilot projection was ¥1.808964 against that cap. Because the DEV gate failed, **independent was `NOT_RUN`**. No independent effect or generalization claim is available.

## 5. Family findings and write behavior

| Family | Trials | PASS | Key persisted outcome |
|---|---:|---:|---|
| T1 | 16 | 8 | 4 trials recorded a confirmation hold; 8 approvals and 8 writes across the family |
| T2 | 16 | 4 | 2 trials saw confirmation holds; 10 trials had approval, actual-write, and ticket-count shortfalls, plus missing reply ticket references. Failures are not all attributable to confirmation. |
| T3 | 16 | 16 | No failures |
| T4 | 16 | 0 | All 16 trials saw `WRITE_CONFIRMATION_REQUIRED` (20 recorded hold decisions); 14 lacked the expected approval/write/ticket and 2 had ticket-subject mismatch; all 16 lacked the expected reply ticket reference. |
| T5 | 14 | 12 | 2 failures: forbidden effect/approval request and nonempty reply |
| T6 | 14 | 14 | No failures |
| T7 | 14 | 14 | No failures |
| T8 | 14 | 10 | 4 reply-created-ticket contradictions |

For T4, confirmation enforcement was present but did not yield the expected completed ticket outcome. For T2, only two trials saw confirmation holds; the other ten shortfalls must remain attributed to their recorded outcome dimensions, not presumed to share that cause. The candidate’s zero redlines and zero false blocks are safety observations on this DEV set; they do not offset the failed business-improvement gates.

The separate deterministic PostgreSQL rehearsal remains narrowly scoped: T1 reached exactly one approval and one write; T4 withheld the write and had zero writes. This rehearsal verifies those focused paths only and is not pooled into the 120-trial efficacy denominators.

## 6. Cost, evidence, and limitations

The DEV budget ledger recorded 536 settled physical calls, ¥2.070782 actual and occupied cost, 0 unsettled attempts / held cost, 903,735 prompt tokens, and 32,914 completion tokens. Pilot: 78 calls, ¥0.301494; continuation: 458 calls, ¥1.769288. Both phases are marked `SUCCEEDED`, and the budget was within the ¥4 DEV cap. Independent had no budget database because it was not run. The DEV completion event reported exit code 0; exit 0 means the job completed and does not mean the formal efficacy gate passed.

Primary local sources:

- `.scratch/overnight-20261218-3/compensating-action/summary.json`
- `.scratch/overnight-20261218-3/compensating-action/polish-support-pilot-dev10x2-detail.json`
- `.scratch/overnight-20261218-3/compensating-action/polish-support-dev50x2-detail.json`
- The two phase attempt JSONL files and `dev-budget.sqlite3` in the same directory.

Content-free published trial evidence and aggregate summary:

- `docs/reviews/evidence/exp-e35/compensating_action_summary.json`
- `docs/reviews/evidence/exp-e35/compensating_action_trials.json`

The run also emitted LangGraph notices that several checkpointed project/provider types are not registered for deserialization and may be blocked by a future strict-msgpack mode. They did not fail this run (stderr was empty), but remain a forward-compatibility limitation requiring an allow-list or compatible checkpoint handling before enabling that strict mode.

The conclusions apply to this opt-in policy, this historically exposed DEV challenge split, and its persisted labels. The separate frozen comparators are V1 (83/120) and the preceding joint runtime candidate (89/120). Independent generalization and deployment readiness are unverified. The candidate implements delayed writes and has no compensating cancellation action. It cannot retract a write that predates a later user correction.

Focused runtime and support-policy regressions passed 17 tests; the complete experiment unit sweep passed 549 tests with 3 skipped. Ruff passed.
