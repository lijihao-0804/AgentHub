import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

import {
  evidenceLevelGuidance,
  executionCoverage,
  executionMetricInfo,
  metricDisplayValue,
  kOneLimitation,
  literalConsistencyLimitation,
  orderedFailureCounts,
  orderedStatisticsVariants,
  orderedTaxonomyVariants,
  passHatKUnavailableReason,
  runExecutionSucceededWithoutTaskSuccess,
  taskOutcomeCounts,
  taskOutcomeUnavailableReason,
  usableInterval,
} from "./evaluation-results.ts";
import type { EvaluationStatisticsVariant } from "./api/evaluation.ts";

test("execution outcomes explain requirements without relabeling legacy attempts or task success", () => {
  for (const [name, title, hint] of [
    ["verified_execution_recall", "目标执行成功覆盖率", /每次执行只能匹配一项.*executed_tool_recall.*尝试/],
    ["execution_contract_met", "执行契约正向满足率", /所有要求均匹配成功且没有未知结果才记 1/],
    ["matched_subsequent_success_rate", "失败后同目标成功匹配率", /明确失败次数.*同一轮.*执行类型、工具和参数.*写操作.*逻辑动作 ID.*不能证明重试因果/],
  ] as const) {
    const info = executionMetricInfo(name, "zh-CN");
    assert.ok(info);
    assert.equal(info.title, title);
    assert.match(info.hint, hint);
    assert.match(info.scope, /声明执行契约.*工具、多步和交互题.*正向覆盖.*终态.*额外动作.*安全.*不代表业务达成.*不改变 task_success/);
    const english = executionMetricInfo(name, "en-US");
    assert.ok(english);
    assert.match(english.scope, /TOOL, MULTI_STEP and INTERACTIVE.*execution contract.*task_success/);
  }
  for (const name of ["executed_tool_recall", "recovery_rate", "causal_recovery_rate", "task_success", "unknown"]) {
    assert.equal(executionMetricInfo(name, "zh-CN"), null);
  }
});

test("only complete and balanced integer evidence counts produce coverage", () => {
  const valid = { planned: 2, available: 1, missing: 1, not_applicable: 0 };
  assert.deepEqual(executionCoverage({ execution_coverage: valid }), valid);
  for (const bad of [null, [], undefined, { ...valid, planned: 3 }, { ...valid, planned: "2" },
    { ...valid, available: true }, { ...valid, available: 0.5, missing: 1.5 },
    { ...valid, not_applicable: -1, missing: 2 }, { ...valid, missing: undefined },
    { ...valid, planned: 2 ** 53, available: 2 ** 53, missing: 0 }]) {
    assert.equal(executionCoverage({ execution_coverage: bad }), null);
  }
  assert.equal(executionCoverage({}), null);
  assert.equal(executionCoverage({ details: { execution_coverage: valid } }), null);
});

test("metric display keeps explicit zero distinct from missing or inapplicable outcomes", () => {
  for (const status of ["NOT_AVAILABLE", "NOT_APPLICABLE", "UNKNOWN"]) {
    assert.equal(metricDisplayValue({ status, value: 0 }), "—");
  }
  for (const value of [null, NaN, Infinity]) {
    assert.equal(metricDisplayValue({ status: "AVAILABLE", value }), "—");
  }
  for (const value of [0, "0", 1, "0.5000"]) {
    assert.equal(metricDisplayValue({ status: "AVAILABLE", value }), String(value));
  }
});

// Keep the actual client paths, response projection and React tables. No HTTP or workspace session.
test("persisted metrics and same-run comparisons render the API projection without pooling counts", async () => {
  const require = createRequire(import.meta.url);
  let locale = "zh-CN";
  const mocks: Record<string, unknown> = {
    "@/lib/evaluation-results": { executionCoverage, executionMetricInfo, metricDisplayValue },
    "@/i18n/provider": { useI18n: () => ({
      locale, t: String, formatNumber: String, formatPercent: String,
    }) },
    "@/components/ui/status-badge": { default: ({ status }: { status: string }) => status },
    "@/components/ui/technical-details": { default: () => null },
    "@/components/ui/states": { EmptyState: () => null },
  };
  function load<T>(path: string): T {
    const code = ts.transpileModule(readFileSync(new URL(path, import.meta.url), "utf8"), {
      fileName: path, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX, esModuleInterop: false },
    }).outputText;
    const mod = {} as T;
    new Function("exports", "require", code)(mod, (id: string) =>
      mocks[id] ?? (id.startsWith("react") ? require(id) : {}));
    return mod;
  }

  // Item rates 1/1 and 1/4 give a persisted macro mean of 0.625, not a pooled 2/5.
  const recall = { name: "verified_execution_recall", evaluator_version: "execution-outcome-v1",
    value: 0.625, numerator: 1.25, denominator: 2, sample_count: 2, status: "AVAILABLE" };
  const coverage = (available: number, missing: number, not_applicable: number) =>
    ({ execution_coverage: { planned: 2, available, missing, not_applicable } });
  const met = { ...recall, name: "execution_contract_met", value: 0, numerator: 0, details: coverage(2, 0, 0) };
  const partial = { ...recall, value: 1, numerator: 1, denominator: 1, sample_count: 1, details: coverage(1, 1, 0) };
  const subsequent = { ...recall, name: "matched_subsequent_success_rate", status: "NOT_APPLICABLE", details: coverage(0, 0, 2),
    value: null, numerator: null, denominator: null, sample_count: 0 };
  const legacy = { ...recall, name: "executed_tool_recall", evaluator_version: "trajectory-v1",
    value: 1, numerator: 2 };
  const base = "/api/v1/workspaces/w%2F1/evaluation/experiment-runs/";
  const replies = new Map<string, unknown>([
    [base + "old/metrics", { run_id: "old", overall: { [legacy.name]: legacy }, variants: {} }],
    [base + "r/metrics", { run_id: "r", overall: { [recall.name]: recall, categories: { TOOL: { [met.name]: met } } },
      variants: { a: { [subsequent.name]: subsequent, categories: { INTERACTIVE: { [recall.name]: partial } } } } }],
    [base + "r/comparisons", [{ baseline_variant_id: "a", candidate_variant_id: "b", metrics: {
      [subsequent.name]: { baseline: subsequent, candidate: { ...subsequent, status: "NOT_AVAILABLE", details: coverage(0, 2, 0) },
        status: "NOT_COMPARABLE", applicable_pairs: 0, paired_win: 0, paired_tie: 0, paired_loss: 0,
        absolute_delta: null, relative_delta: null },
    } }]],
  ]);
  mocks["@/lib/api/client"] = { apiRequest(url: string, _auth: string, options?: unknown) {
    assert.equal(options, undefined);
    assert.ok(replies.has(url), url);
    const response = replies.get(url);
    replies.delete(url);
    return Promise.resolve(response);
  } };
  const api = load<typeof import("./api/evaluation")>("./api/evaluation.ts");
  mocks["@/lib/api/evaluation"] = api;
  const { MetricsView, ComparisonView } = load<typeof import("../app/evaluations/runs/[runId]/workflow-sections")>(
    "../app/evaluations/runs/[runId]/workflow-sections.tsx");
  const input = { workspaceId: "w/1", accessToken: "" };
  const variantLabel = String;
  const render = async (id: string) => renderToStaticMarkup(createElement(MetricsView, {
    payload: await api.getExperimentRunMetrics(input, id), variantLabel,
  }));
  const old = await render("old");
  assert.match(old, /executed_tool_recall.*1<span.*2\/2/);
  assert.doesNotMatch(old, /宏平均|verified_execution_recall|execution_contract_met|matched_subsequent_success_rate/);
  const html = await render("r");
  assert.match(html, /目标执行成功覆盖率.*可用重复结果.*等权.*0[.]625.*按题等权宏平均/);
  assert.match(html, /TOOL.*执行契约正向满足率.*>0<div.*失败后同目标成功匹配率.*NOT_APPLICABLE.*>—<.*INTERACTIVE.*目标执行成功覆盖率/);
  assert.match(html, /可评 2\/2 次，缺证 0 次，不适用 0 次.*可评 0\/2 次，缺证 0 次，不适用 2 次/);
  assert.match(html, /INTERACTIVE.*>1<div.*证据不全.*可评 1\/2 次，缺证 1 次，不适用 0 次/);
  assert.equal(html.match(/可评 /g)?.length, 3);
  assert.doesNotMatch(html, /1[.]25\/2|0\/0|2\/5|>0[.]4<|100%|causal_recovery_rate|有效恢复/);
  const [comparison] = await api.listExperimentComparisons(input, "r");
  const paired = renderToStaticMarkup(createElement(ComparisonView, { comparison, variantLabel }));
  assert.match(paired, /失败后同目标成功匹配率.*同次运行的变体对比.*>—<.*NOT_COMPARABLE/);
  assert.doesNotMatch(paired, /winsTiesLosses|跨实验/);
  assert.match(paired, /可评 0\/2 次，缺证 0 次，不适用 2 次.*可评 0\/2 次，缺证 2 次，不适用 0 次/);
  locale = "en-US";
  const english = renderToStaticMarkup(createElement(ComparisonView, { comparison, variantLabel }));
  assert.match(english, /Matched subsequent success rate.*same turn.*logical action ID.*does not prove a causal retry/);
  assert.match(english, /positive coverage only.*final state.*extra actions.*safety/);
  assert.match(english, /Assessable 0\/2 attempts, missing evidence 0, not applicable 2.*Incomplete evidence.*missing evidence 2/);
  const unavailable = renderToStaticMarkup(createElement(MetricsView, { variantLabel, payload: {
    run_id: "r", variants: {}, overall: { [met.name]: { ...partial, name: met.name, details: coverage(0, 2, 0) },
      [recall.name]: { ...recall, details: coverage(2, 1, 0) } },
    snapshot_id: "", evaluator_manifest_hash: "", case_result_set_hash: "", metrics_hash: "",
  }}));
  assert.match(unavailable, /Positive execution contract fulfillment rate.*>—<.*Assessable 0\/2 attempts/);
  assert.equal(unavailable.match(/Assessable/g)?.length, 1);
  assert.doesNotMatch(unavailable, /100%|>1</);
  assert.equal(replies.size, 0);
});

function variant(
  overrides: Partial<EvaluationStatisticsVariant> = {},
): EvaluationStatisticsVariant {
  return {
    k: 2,
    case_count: 4,
    complete_case_count: 4,
    incomplete_case_count: 0,
    trial_count: 8,
    known_trial_count: 8,
    unknown_trial_count: 0,
    success_count: 0,
    success_rate: 0,
    success_coverage_rate: 1,
    complete_case_rate: 1,
    pass_hat_k: 0,
    pass_hat_k_all_cases: 0,
    trial_variance: 0,
    consistency_at_k: 0,
    literal_consistency_at_k: 0,
    success_rate_interval: { method: "jeffreys", lower: 0, upper: 0.3 },
    reliability_note: "fixture",
    mde: null,
    variant_id: "variant-1",
    variant_label: "Candidate",
    ...overrides,
  };
}

test("task outcome counts preserve zero while separating known and unknown trials", () => {
  const summary = variant({
    trial_count: 8,
    known_trial_count: 6,
    unknown_trial_count: 2,
    success_count: 0,
  });

  assert.deepEqual(taskOutcomeCounts(summary), {
    trialCount: 8,
    knownTrialCount: 6,
    successCount: 0,
    failureCount: 6,
    unknownTrialCount: 2,
  });
});

test("inconsistent backend counts are unavailable instead of recomputed", () => {
  const summary = variant({
    trial_count: 8,
    known_trial_count: 6,
    unknown_trial_count: 1,
  });

  assert.equal(taskOutcomeCounts(summary), null);
});

test("a successful execution with a zero task score remains distinguishable", () => {
  assert.equal(runExecutionSucceededWithoutTaskSuccess("SUCCEEDED", variant()), true);
  assert.equal(
    runExecutionSucceededWithoutTaskSuccess(
      "SUCCEEDED",
      variant({ known_trial_count: 0, unknown_trial_count: 8, success_rate: null }),
    ),
    false,
  );
});

test("backend null rates retain an explicit null reason", () => {
  const summary = variant({ success_rate: null });
  assert.match(taskOutcomeUnavailableReason(summary, "zh-CN") ?? "", /null/);
});

test("an absent or malformed interval stays unavailable", () => {
  assert.equal(usableInterval(null), null);
  assert.equal(usableInterval({ method: "jeffreys", lower: 0.8, upper: 0.2 }), null);
  assert.deepEqual(usableInterval({ method: "jeffreys", lower: 0, upper: 0 }), {
    method: "jeffreys",
    lower: 0,
    upper: 0,
  });
});

test("evidence guidance preserves controlled and deterministic restrictions", () => {
  assert.match(evidenceLevelGuidance("CONTROLLED_SIMULATION", "en-US").guidance, /open production/);
  assert.match(
    evidenceLevelGuidance("DETERMINISTIC_CONFORMANCE", "zh-CN").guidance,
    /不代表模型准确率/,
  );
  assert.equal(evidenceLevelGuidance(null, "en-US").level, null);
});

test("K=1 and literal consistency both state their limits", () => {
  assert.match(kOneLimitation("en-US"), /one trial/);
  assert.match(literalConsistencyLimitation("zh-CN"), /语义正确/);
  assert.match(literalConsistencyLimitation("zh-CN"), /全部 K 次 trial 都成功/);
  assert.match(literalConsistencyLimitation("en-US"), /K trials succeeded/);
  assert.match(literalConsistencyLimitation("en-US"), /hashes are identical/);
  assert.match(
    passHatKUnavailableReason(
      variant({ complete_case_count: 0, pass_hat_k: null }),
      "en-US",
    ) ?? "",
    /K=2/,
  );
});

test("old or malformed variant maps degrade without inventing rows", () => {
  assert.deepEqual(orderedStatisticsVariants({}), []);
  assert.deepEqual(orderedStatisticsVariants({ variants: null }), []);
  assert.deepEqual(orderedStatisticsVariants({ variants: { broken: null } }), []);

  const [legacy] = orderedStatisticsVariants({
    variants: {
      "variant-id": {
        ...variant(),
        variant_label: null,
      },
    },
  });
  assert.equal(legacy.id, "variant-id");
  assert.equal(legacy.variant.variant_label, "variant-id");

  assert.deepEqual(orderedTaxonomyVariants({}), []);
  assert.deepEqual(orderedTaxonomyVariants({ variants: [] }), []);
  const [taxonomy] = orderedTaxonomyVariants({
    variants: {
      "taxonomy-id": {
        case_count: 1,
        labeled_case_count: 0,
        counts: null,
        variant_label: null,
      },
    },
  });
  assert.equal(taxonomy.id, "taxonomy-id");
  assert.equal(taxonomy.variant.variant_label, "taxonomy-id");
});

test("malformed failure counts are omitted rather than coerced", () => {
  assert.deepEqual(orderedFailureCounts(undefined), []);
  assert.deepEqual(
    orderedFailureCounts({
      zero: 0,
      valid: 2,
      negative: -1,
      fraction: 1.5,
      string: "3",
    }),
    [
      ["valid", 2],
      ["zero", 0],
    ],
  );
});
