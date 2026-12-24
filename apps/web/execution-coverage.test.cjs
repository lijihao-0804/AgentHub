const assert = require("node:assert/strict");
const test = require("node:test");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { createElement } = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

// Keep the actual client paths, response projection and React tables. No HTTP or workspace session.
test("persisted metrics and same-run comparisons render the API projection without pooling counts", async () => {
  let locale = "zh-CN";
  const mocks = {
    "@/i18n/provider": { useI18n: () => ({
      locale, t: String, formatNumber: String, formatPercent: String, formatDateTime: String, statusLabel: String,
    }) },
    "@/components/ui/technical-details": { default: () => null },
    "@/components/ui/states": { EmptyState: () => null },
  };
  function load(file) {
    const code = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
      fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX, esModuleInterop: false },
    }).outputText;
    const mod = {};
    new Function("exports", "require", code)(mod, (id) =>
      mocks[id] ?? (id.startsWith("react") ? require(id) : {}));
    return mod;
  }

  mocks["@/components/ui/badge-tones"] = load("components/ui/badge-tones.ts");
  mocks["@/components/ui/status-badge"] = load("components/ui/status-badge.tsx");
  mocks["@/lib/evaluation-results"] = load("lib/evaluation-results.ts");

  // Item rates 1/1 and 1/4 give a persisted macro mean of 0.625, not a pooled 2/5.
  const recall = { name: "verified_execution_recall", evaluator_version: "execution-outcome-v1",
    value: 0.625, numerator: 1.25, denominator: 2, sample_count: 2, status: "AVAILABLE" };
  const coverage = (available, missing, not_applicable) =>
    ({ execution_coverage: { planned: 2, available, missing, not_applicable } });
  const met = { ...recall, name: "execution_contract_met", value: 0, numerator: 0, details: coverage(2, 0, 0) };
  const partial = { ...recall, value: 1, numerator: 1, denominator: 1, sample_count: 1, details: coverage(1, 1, 0) };
  const subsequent = { ...recall, name: "matched_subsequent_success_rate", status: "NOT_APPLICABLE", details: coverage(0, 0, 2),
    value: null, numerator: null, denominator: null, sample_count: 0 };
  const legacy = { ...recall, name: "executed_tool_recall", evaluator_version: "trajectory-v1",
    value: 1, numerator: 2 };
  const base = "/api/v1/workspaces/w%2F1/evaluation/experiment-runs/";
  const replies = new Map([
    [base + "old/metrics", { run_id: "old", overall: { [legacy.name]: legacy }, variants: {} }],
    [base + "r/metrics", { run_id: "r", overall: { [recall.name]: recall, categories: { TOOL: { [met.name]: met } } },
      variants: { a: { [subsequent.name]: subsequent, categories: { INTERACTIVE: { [recall.name]: partial } } } } }],
    [base + "r/comparisons", [{ baseline_variant_id: "a", candidate_variant_id: "b", metrics: {
      [subsequent.name]: { baseline: subsequent, candidate: { ...subsequent, status: "NOT_AVAILABLE", details: coverage(0, 2, 0) },
        status: "NOT_COMPARABLE", applicable_pairs: 0, paired_win: 0, paired_tie: 0, paired_loss: 0,
        absolute_delta: null, relative_delta: null },
    } }]],
  ]);
  mocks["@/lib/api/client"] = { apiRequest(url, _auth, options) {
    assert.equal(options, undefined);
    assert.ok(replies.has(url), url);
    const response = replies.get(url);
    replies.delete(url);
    return Promise.resolve(response);
  } };
  const api = load("lib/api/evaluation.ts");
  mocks["@/lib/api/evaluation"] = api;
  const { MetricsView, ComparisonView } = load("app/evaluations/runs/[runId]/workflow-sections.tsx");
  const input = { workspaceId: "w/1", accessToken: "" };
  const variantLabel = String;
  const render = async (id) => renderToStaticMarkup(createElement(MetricsView, {
    payload: await api.getExperimentRunMetrics(input, id), variantLabel, succeeded: true,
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
  assert.match(old, /tone-success/);
  assert.doesNotMatch(old, /执行证据覆盖/);
  assert.match(html, /执行证据覆盖.*覆盖未知.*tone-info.*tone-warning/);
  assert.doesNotMatch(html, /tone-success/);

  for (locale of ["zh-CN", "en-US"]) {
    const mixed = renderToStaticMarkup(createElement(MetricsView, {
      variantLabel, succeeded: true, payload: { variants: {}, overall: {
        old: legacy, incomplete: partial, unknown: { ...met, status: "UNKNOWN", value: 0.88 },
        invalid: { ...subsequent, status: "AVAILABLE", value: 0.77, details: coverage(1, 2, 0) },
      } },
    }));
    assert.match(mixed, locale === "zh-CN" ? /执行证据覆盖.*覆盖未知.*证据不全/ :
      /Execution evidence coverage.*Coverage unknown.*Incomplete evidence/);
    assert.equal(mixed.match(/tone-success/g)?.length, 1); // Only the legacy availability badge.
    assert.match(mixed, /executed_tool_recall.*tone-success.*2\/2/);
    assert.doesNotMatch(mixed, /0\.88|0\.77/);

    const unknown = renderToStaticMarkup(createElement(ComparisonView, {
      variantLabel, succeeded: true, comparison: { ...comparison, status: "COMPLETE", metrics: {
        [met.name]: { baseline: met, candidate: met, status: "UNKNOWN", direction: "HIGHER_IS_BETTER", applicable_pairs: 1,
          absolute_delta: 0.94, relative_delta: 0.95, paired_win: 1, paired_loss: 0, paired_tie: 0 },
      } },
    }));
    assert.match(unknown, /UNKNOWN/);
    assert.doesNotMatch(unknown, /tone-success|winsTiesLosses|0\.94|0\.95/);
  }

  const pair = { direction: "HIGHER_IS_BETTER", status: "COMPLETE", applicable_pairs: 1,
    absolute_delta: 1, relative_delta: null, paired_win: 1, paired_loss: 0, paired_tie: 0 };
  const compare = candidate => renderToStaticMarkup(createElement(ComparisonView, {
    variantLabel, succeeded: true, comparison: { ...comparison, status: "COMPLETE", metrics: {
      [recall.name]: { ...pair, baseline: { ...met, name: recall.name }, candidate },
    } },
  }));
  const known = compare({ ...partial, details: coverage(1, 0, 1) });
  assert.match(known, /metricColumns.delta">1<.*winsTiesLosses/);
  assert.doesNotMatch(known, /tone-success|UNKNOWN/);
  const noEvidence = compare({ ...partial, details: coverage(0, 2, 0) });
  assert.match(noEvidence, /metricColumns.delta">—<.*UNKNOWN/);
  assert.doesNotMatch(noEvidence, /tone-success|winsTiesLosses/);

  // Drive the real workflow through the asynchronous list loaders, then change
  // the parent status while a previous PASS is still held in component state.
  const state = [], effects = [];
  let index = 0;
  function memo(fn, deps) {
    const slot = index++;
    if (!state[slot] || deps.some((value, i) => value !== state[slot].deps[i])) {
      state[slot] = { fn, deps };
    }
    return state[slot].fn;
  }
  mocks.react = {
    useState(value) {
      const slot = index++;
      if (!(slot in state)) state[slot] = value;
      return [state[slot], next => { state[slot] = typeof next === "function" ? next(state[slot]) : next; }];
    },
    useRef: value => state[index++] ??= { current: value },
    useCallback: memo,
    useEffect(fn, deps) { if (memo(fn, deps) === fn) effects.push(fn); },
  };
  mocks["@/components/providers/session-provider"] = { useFrontendSession: () => ({ permissions: [] }) };
  mocks["@/components/ui/states"] = { Panel: ({ children }) => children, EmptyState: () => null,
    InlineError: () => null, LoadingState: () => null };
  mocks["@/components/evaluation/paired-success"] = { default: () => null };
  mocks["next/link"] = { default: "a" };
  mocks["@/lib/api/evaluation"] = {
    ...api,
    getExperimentRunMetrics: async () => ({ variants: {}, overall: { legacy, partial } }),
    listExperimentComparisons: async () => [{ ...comparison, status: "COMPLETE", id: "c" }],
    getExperimentAblation: async () => null,
    listReleaseGatePolicies: async () => [],
    listReleaseGateDecisions: async () => [{ id: "gate", comparison_id: "c", status: "PASS",
      reasons: [], rule_results: [] }],
  };
  const Workflow = load("app/evaluations/runs/[runId]/workflow-sections.tsx").default;
  function view(status) {
    index = 0;
    return renderToStaticMarkup(createElement(Workflow, {
      input, run: { id: "r", purpose: "RELEASE_GATE", split: "HOLDOUT", status },
      terminal: true, variants: [{ id: "b", agent_id: "agent", agent_version_id: "version" }],
    }));
  }
  for (let i = 0; i < 4; i++) {
    view("SUCCEEDED");
    for (const effect of effects.splice(0)) effect();
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.match(view("SUCCEEDED"), /tone-success.*PASS.*playground\?version=version/);
  for (locale of ["zh-CN", "en-US"]) {
    for (const status of ["FAILED", "CANCELLED", "UNKNOWN"]) {
      const blocked = view(status);
      assert.match(blocked, locale === "zh-CN" ? /发布门禁不可用/ : /successful parent run/);
      assert.match(blocked, /executed_tool_recall/);
      assert.doesNotMatch(blocked, /tone-success|>PASS<|playground|testPassedVersion/);
    }
  }
});
