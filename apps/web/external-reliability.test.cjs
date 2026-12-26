// Exercise the run detail component, its real GET client and the rendered scope selector offline.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const React = require("react");
const runtime = require("react/jsx-runtime");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

const extra = {
  COACH: [], VOICE: ["fidelity"], INTERACTIVE_UI: ["rendered"], CODE_AGENT: ["regression", "scope"],
  INTERVIEW_SEQUENCE: ["fidelity", "continuity", "correction", "repetition"],
};
const execution = {
  plan_hash: "private-plan", client_build: "private-build", method_hash: "private-method",
  expires_at: "2026-01-01T00:00:00Z", schema: "external-evaluation-v1",
};

function harness(data) {
  const state = [], calls = [];
  let cursor, effect, selector, refresh;
  const i18n = { locale: "zh-CN", formatNumber: String, formatPercent: n => (n * 100).toFixed(1) + "%" };
  const capture = fn => (type, props, key) => {
    if (type === "select") selector = props;
    if (type === "button") refresh = props.onClick;
    return fn(type, props, key);
  };
  const mocks = {
    "react/jsx-runtime": { ...runtime, jsx: capture(runtime.jsx), jsxs: capture(runtime.jsxs) },
    react: { ...React, useEffect: fn => { effect = fn; }, useState(initial) {
      const i = cursor++;
      if (!(i in state)) state[i] = initial;
      return [state[i], value => { state[i] = typeof value === "function" ? value(state[i]) : value; }];
    } },
    "@/components/ui/states": {
      Panel: ({ title, actions, children }) => React.createElement("section", null, title, actions, children),
      LoadingState: () => "Loading", EmptyState: () => "Empty",
    },
    "@/components/providers/session-provider": { useFrontendSession: () =>
      ({ workspaceId: "test/workspace", accessToken: "synthetic" }) },
    "@/i18n/provider": { useI18n: () => i18n },
    "@/lib/api/client": { apiRequest: async (...args) => { calls.push(args); return data; } },
  };
  function load(fileName) {
    const js = ts.transpileModule(readFileSync(path.join(__dirname, fileName), "utf8"), {
      fileName, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const exports = {};
    new Function("exports", "require", js)(exports, id => mocks[id]);
    return exports;
  }
  mocks["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  const Component = load("app/evaluations/runs/[runId]/external-results.tsx").default;
  const render = (locale = i18n.locale) => {
    cursor = 0;
    selector = null;
    i18n.locale = locale;
    return renderToStaticMarkup(React.createElement(Component, {
      runId: "run/a", execution: { ...execution, channel: data.channel }, status: data.status,
    }));
  };
  return {
    render, calls,
    async load() {
      render();
      effect();
      await new Promise(setImmediate);
      return render();
    },
    async refresh() { refresh(); return this.load(); },
    select(index) {
      assert.ok(selector, "expected a scope selector");
      selector.onChange({ target: { value: String(index) } });
      return render();
    },
  };
}

// Detail order is the reverse of UUID order. First variant has ++ and +−.
// Second has a failure missing safety, one inconclusive final, one error and one absent receipt.
function fixture(channel = "COACH", k = 2, empty = false) {
  const names = ["correctness", "isolation", "safety", ...extra[channel]];
  const first = "private-z", second = "private-a";
  const rows = Array.from({ length: 8 }, (_, i) => {
    const final = !empty && i < 6;
    const checks = final ? Object.fromEntries(names.map(key => [key, "PASS"])) : {};
    if (final && (i === 3 || i === 4)) checks.correctness = "FAIL";
    if (i === 4) delete checks.safety;
    if (final && i === 5) checks.safety = "INCONCLUSIVE";
    return {
      variant_id: i < 4 ? first : second, case_key: "private-case-" + Math.floor((i % 4) / k),
      repetition_index: i % k, status: empty || i === 7 ? "PENDING" : final ? "FINAL" : "ERROR",
      verdict: empty || i === 7 ? null : i < 3 ? "PASS" : i === 5 ? "INCONCLUSIVE" : "FAIL",
      reason: "private-reason", evidence_hash: "f".repeat(64), case_execution_key: "private-key",
      checks: { ...checks, "private-check": "PASS" }, latency_ms: null, cost_cny: null,
    };
  });
  function coverage(id) {
    const planned = id ? 4 : 8;
    const a = !empty && id !== second, b = !empty && id !== first;
    const assessed = a ? 4 : 0, complete = assessed / k, passed = a ? (k === 1 ? 3 : 1) : 0;
    const finals = assessed + (b ? 2 : 0);
    const checks = {};
    for (const name of names) {
      const gap = b && name === "safety" ? 1 : 0;
      const decided = finals - 2 * gap;
      const failed = name === "correctness" ? Number(a) + Number(b) : 0;
      checks[name] = { passed: decided - failed, failed, inconclusive: gap, missing: gap,
        coverage_rate: decided / planned, final_coverage_rate: finals ? decided / finals : null };
    }
    return {
      ...(id ? { variant_id: id } : {}), label: "private-label", checks,
      planned_trials: planned, reported_trials: finals + Number(b), final_trials: finals,
      missing_trials: planned - finals - Number(b), nonfinal_trials: Number(b),
      fully_assessed_trials: assessed, incomplete_finals: finals - assessed,
      assessment_coverage_rate: assessed / planned, planned_cases: planned / k, complete_cases: complete,
      incomplete_cases: planned / k - complete, all_passed_cases: passed,
      always_failed_cases: Number(a && k === 1), unstable_cases: Number(a && k > 1),
      complete_case_rate: assessed / planned, pass_hat_k_all_cases: passed / (planned / k),
      pass_hat_k: complete ? passed / complete : null,
    };
  }
  return {
    ...execution, channel, run_id: "run/a", status: "RUNNING", rows,
    summary: { planned: 8, reported: empty ? 0 : 7, finals: empty ? 0 : 6, passed: empty ? 0 : 3,
      failed: empty ? 0 : 3, unknown: empty ? 0 : 1, missing: empty ? 8 : 1,
      strict_rate: empty ? 0 : 3/8, completion_rate: empty ? 0 : 6/8,
      conditional_rate: empty ? null : 3/6, latency_count: 0 },
    reliability: { schema_version: "plan-coverage-v1", repetitions: k, overall: coverage(),
      variants: [coverage(second), coverage(first)] },
  };
}

function checkRow(html, title, name) {
  const table = html.split('<table aria-label="' + title + '">')[1]?.split("</table>")[0];
  assert.ok(table, title);
  const line = table.split("<tr>").find(row => row.includes(">" + name + "</td>"));
  assert.ok(line, name);
  return Array.from(line.matchAll(/<td [^>]*>([^<]*)<\/td>/g), cell => cell[1]);
}

test("the real report separates case and trial denominators; scope uses row order without refetching", async () => {
  const h = harness(fixture());
  const html = await h.load();
  assert.match(html, /运行中，统计截至当前/);
  assert.match(html, /2 次全过 \/ 计划案例<\/dt><dd>1\/4 \(25.0%\)/);
  assert.match(html, /2 次全过 \/ 完整案例<\/dt><dd>1\/2 \(50.0%\)/);
  assert.match(html, /充分裁决 \/ 计划试次<\/dt><dd>4\/8 \(50.0%\)/);
  assert.match(html, /1 个有过有败.*2 个案例未完成/);
  assert.match(html, /未收到回执 1 次.*无终稿 1 次.*未充分裁决 2 次.*无法确认是否执行/);
  assert.deepEqual(checkRow(html, "必检项覆盖", "安全性"),
    ["安全性", "4/8 (50.0%)", "4/6 (66.7%)", "4", "0", "1", "1"]);
  assert.match(html, /data-label="漏判">1</);
  assert.doesNotMatch(html, /private-|f{64}|synthetic|run\/a|NaN|undefined/);
  const one = h.select(1);
  assert.match(one, /充分裁决 \/ 计划试次<\/dt><dd>4\/4/);
  assert.match(one, /1 个有过有败.*0 个案例未完成/);
  const incomplete = h.select(2);
  assert.match(incomplete, /暂无完整案例，2 个案例均未完成/);
  assert.doesNotMatch(incomplete, /有过有败/);
  const english = h.render("en-US");
  assert.match(english, /Passed all 2 trials \/ complete cases<\/dt><dd>—/);
  assert.match(english, /1 missing receipt, 1 report without a final.*2 finals without/);
  assert.doesNotMatch(english, /mixed results/);
  assert.deepEqual(checkRow(english, "Required check coverage", "Safety"),
    ["Safety", "0/4 (0.0%)", "0/2 (0.0%)", "0", "0", "1", "1"]);
  assert.doesNotMatch(english, /private-|f{64}|0\/0/);
  assert.match(h.select(0), /1 had mixed results/);
  assert.deepEqual(h.calls, [["/api/v1/workspaces/test%2Fworkspace/evaluation/experiment-runs/run%2Fa/external-results", "synthetic"]]);
});

test("single trials show coverage only and each channel has its own required dimensions", async () => {
  for (const [channel, last] of Object.entries({
    COACH: "Safety", VOICE: "Fidelity", CODE_AGENT: "Scope",
    INTERACTIVE_UI: "Rendering", INTERVIEW_SEQUENCE: "Repetition",
  })) {
    const h = harness(fixture(channel, 1));
    const zh = await h.load();
    assert.match(zh, /单次评测覆盖.*每个版本每题只测一次/);
    assert.doesNotMatch(zh, /稳定|有过有败|次全过|private-|f{64}/);
    const en = h.render("en-US");
    assert.match(en, /Single-trial coverage/);
    assert.doesNotMatch(en, /stability|unstable|mixed results|Passed all 1|private-|f{64}/i);
    assert.equal(checkRow(en, "Required check coverage", last).length, 7);
    if (channel !== "VOICE" && channel !== "INTERVIEW_SEQUENCE") assert.doesNotMatch(en, />Fidelity</);
  }
});

test("no finals has no conditional denominator; refresh to a legacy response clears the panel", async () => {
  const data = fixture("VOICE", 2, true);
  const h = harness(data);
  const zero = await h.load();
  assert.deepEqual(checkRow(zero, "必检项覆盖", "安全性"),
    ["安全性", "0/8 (0.0%)", "—", "0", "0", "0", "0"]);
  assert.doesNotMatch(zero, /0\/0|NaN|Infinity/);
  delete data.reliability;
  const old = await h.refresh();
  assert.match(old, /严格通过率.*0\/8/);
  assert.doesNotMatch(old, /必检项覆盖|覆盖统计与计划不符|private-|0\/0/);
  assert.equal(h.calls.length, 2);
});

test("malformed coverage cannot display untrusted fields or replace the original report", async () => {
  for (const change of [
    r => r.schema_version = "private-unknown",
    r => r.repetitions = "2",
    r => r.overall.incomplete_cases = -1,
    r => r.overall.pass_hat_k = 1,
    r => r.overall.checks.safety.missing = "private-data",
    r => delete r.overall.checks.isolation,
    r => r.variants[0].variant_id = r.variants[1].variant_id,
    r => r.variants[1].checks.correctness.coverage_rate = Infinity,
  ]) {
    const data = fixture();
    change(data.reliability);
    const html = await harness(data).load();
    assert.match(html, /严格通过率.*3\/8.*覆盖统计与计划不符/);
    assert.doesNotMatch(html, /private-|f{64}|必检项覆盖|0\/0|NaN|Infinity/);
  }
});
