import assert from "node:assert/strict";
import test from "node:test";
import type { EvaluationCaseEvidenceStep, EvaluationCaseResult, PairedSuccessReport } from "./api/evaluation.ts";
import { firstVisibleDifference, indexPairedTrials, matchesPair, pairIdentity } from "./evaluation-results.ts";

const identity = { run_id: "r", baseline_variant_id: "a", candidate_variant_id: "b" };
const row = {
  case_key: "fixture", delta: -1, matched_repetitions: 1,
  planned_repetitions: 2, baseline_missing: 0, candidate_missing: 1,
};

test("a matched regression can also be incomplete, unknown outcomes have no direction", () => {
  assert.ok(matchesPair(row, "regression"));
  assert.ok(matchesPair(row, "incomplete"));
  assert.ok(matchesPair({ ...row, delta: 1 }, "improvement"));
  for (const delta of [null, 0]) {
    assert.ok(!matchesPair({ ...row, delta }, "regression"));
    assert.ok(!matchesPair({ ...row, delta }, "improvement"));
  }
  assert.ok(!matchesPair({ ...row, matched_repetitions: 2 }, "incomplete"));
});

test("legacy, wrong-run and same-side reports cannot locate evidence", () => {
  const report: PairedSuccessReport = {
    cases: [row], delta: -1, planned_repetitions: 2, missing_repetitions: 1,
    pair_count: 1, interval: null,
  };
  assert.equal(pairIdentity(report, "r"), null);
  assert.equal(pairIdentity({ ...report, ...identity }, "other"), null);
  assert.equal(pairIdentity({ ...report, ...identity, baseline_variant_id: "b" }, "r"), null);
  assert.deepEqual(pairIdentity({ ...report, ...identity }, "r"), identity);
});

function trial(id: string, variant: string, n: number) {
  return {
    id, experiment_variant_id: variant, case_key: "fixture", workspace_id: "w",
    experiment_run_id: "r", repetition_index: n, status: "SUCCEEDED",
    cost_amount: null, cost_currency: null, observation: { content: "private" },
    task_success: { status: "UNKNOWN", value: 0, reason: "private" },
  } as unknown as EvaluationCaseResult;
}

test("lookup follows paging, preserves missing sides and excludes raw fields", async () => {
  const trials = [trial("1", "b", 1), trial("2", "c", 0), trial("3", "a", 0), trial("4", "a", 1)];
  const result = await indexPairedTrials(identity, "w", async offset => ({
    total: trials.length, items: trials.slice(offset, offset + 2),
  }), () => true);
  const pairs = result?.get("fixture");
  assert.equal(pairs?.get(0)?.candidate, undefined);
  assert.equal(pairs?.get(1)?.baseline?.id, "4");
  assert.equal(pairs?.get(1)?.candidate?.id, "1");
  assert.equal(pairs?.get(1)?.candidate?.score, null);
  assert.doesNotMatch(JSON.stringify([...pairs!.values()]), /private/);
});

test("reject mismatched or ambiguous evidence, and stop when the view closes", async () => {
  const a = trial("1", "a", 0);
  for (const items of [[a, a], [a, trial("2", "a", 0)], [{ ...a, workspace_id: "other" }],
    [{ ...a, experiment_run_id: "other" }], [{ ...a, repetition_index: -1 }], []]) {
    await assert.rejects(indexPairedTrials(identity, "w", async () => ({
      total: items.length || 1, items,
    }), () => true));
  }
  assert.equal(await indexPairedTrials(identity, "w", async () => ({ total: 2, items: [a] }), () => false), null);
});

test("first visible difference uses projected order, ignores execution IDs and returns no digest", () => {
  const step: EvaluationCaseEvidenceStep = {
    step_order: 1, step_type: "ACTION", status: "OK", agent_run_id: "left",
    logical_action_id: "x", tool_name: "lookup", arguments_hash: "private",
    policy_decision: null, error_code: null,
  };
  const other = { ...step, agent_run_id: "right", logical_action_id: "y" };
  assert.equal(firstVisibleDifference([step], [other]), null);
  assert.deepEqual(firstVisibleDifference([step, step], [other, { ...other, arguments_hash: "other" }]),
    { position: 2, field: "arguments_hash" });
  assert.deepEqual(firstVisibleDifference([step], []), { position: 1, field: "coverage" });
  assert.equal(firstVisibleDifference([], []), null);
});
