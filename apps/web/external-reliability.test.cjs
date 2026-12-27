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
  let cursor, effect, selector, filter, refresh, inspect, clear, dispose;
  const session = { workspaceId: "test/workspace", accessToken: "synthetic", userId: "user-a", sessionId: 1 };
  const props = { runId: "run/a", execution: { ...execution, channel: data.channel }, status: data.status };
  const i18n = { locale: "zh-CN", formatNumber: String, formatPercent: n => (n * 100).toFixed(1) + "%" };
  const capture = fn => (type, props, key) => {
    if (type === "select" && typeof props.value === "number") selector = props;
    if (type === "select" && typeof props.value === "string") filter = props;
    if (type === "button" && /刷新结果|Refresh results/.test(props.children)) refresh = props.onClick;
    if (type === "button" && /查看|Inspect/.test(props.children)) inspect = props.onClick;
    if (type === "button" && /清除筛选|Clear filters/.test(props.children)) clear = props.onClick;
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
    "@/components/providers/session-provider": { useFrontendSession: () => session },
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
    selector = filter = refresh = inspect = clear = null;
    i18n.locale = locale;
    const html = renderToStaticMarkup(React.createElement(Component, props));
    state.length = cursor; // Drop hooks for unmounted report children.
    return html;
  };
  return {
    render, calls, session, props,
    async load() {
      render();
      dispose?.();
      dispose = effect();
      await new Promise(setImmediate);
      return render();
    },
    async refresh() { refresh(); return this.load(); },
    inspect() {
      assert.ok(inspect, "expected an actionable next check");
      inspect();
      return render();
    },
    filter(value) {
      assert.ok(filter?.children[1].some(option => option.props.value === value), "expected filter " + value);
      filter.onChange({ target: { value } });
      return render();
    },
    clear() {
      assert.ok(clear, "expected a clear action");
      clear();
      return render();
    },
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
  assert.match(zero, /查看 2 个版本的明细/);
  const all = h.inspect();
  assert.match(all, /未收到回执（8 次）/);
  assert.match(details(all), /版本 1 \(4\).*版本 2 \(4\)/);
  assert.match(h.select(1), /未收到回执（4 次）/);
  assert.equal(h.calls.length, 1);
  delete data.reliability;
  const old = await h.refresh();
  assert.match(old, /严格通过率.*0\/8/);
  assert.doesNotMatch(old, /必检项覆盖|覆盖统计与计划不符|private-|0\/0|external-priority|筛选问题/);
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
    assert.doesNotMatch(html, /private-|f{64}|必检项覆盖|0\/0|NaN|Infinity|external-priority|筛选问题/);
  }
});

function priority(html) {
  const text = html.match(/<div class="external-priority">(.*?)<\/div>/)?.[1];
  assert.ok(text, "expected a prioritised check");
  return text.replace(/<[^>]+>/g, " ");
}

function details(html) {
  const text = html.split('class="external-detail-heading"')[1];
  assert.ok(text);
  return text.slice(text.indexOf("<details"));
}

test("the first action distinguishes unreported UNKNOWN from a reported UNKNOWN and opens the right variant", async () => {
  const data = fixture();
  data.status = "SUCCEEDED";
  data.rows[7].status = "UNKNOWN";
  Object.assign(data.rows[6], { status: "UNKNOWN", verdict: "INCONCLUSIVE" });
  Object.assign(data.summary, { unknown: 2, failed: 2 });
  const h = harness(data);
  const html = await h.load();
  assert.match(priority(html), /先核对缺失的回执.*计划 8 次，1 次尚无回执，无法确认是否执行/);
  assert.match(html, /查看版本 2 的明细/);
  const first = h.inspect();
  assert.match(details(first), /<details open="".*版本 2 \(1\).*重复索引">1.*状态">未知.*自报判定">—/);
  assert.doesNotMatch(details(first), /版本 1|重复索引">0/);
  assert.match(priority(h.render("en-US")), /Check missing receipts first.*1 of 4 planned trials/);
  assert.match(details(h.filter("nonfinal")), /Variant 2 \(1\).*Repetition index">0.*UNKNOWN.*INCONCLUSIVE/);
  assert.match(details(h.filter("omitted-safety")), /Variant 2 \(1\).*FAIL.*Required checks missing.*safety/);
  const undecided = details(h.filter("undecided-safety"));
  assert.match(undecided, /Variant 2 \(1\).*INCONCLUSIVE/);
  assert.doesNotMatch(undecided, /Required checks missing/);
  assert.match(details(h.filter("incomplete")), /Variant 2 \(2\)/);
  const reset = h.clear();
  assert.match(details(reset), /Variant 1 \(4\).*Variant 2 \(4\)/);
  assert.doesNotMatch(reset, /Clear filters|private-|synthetic|f{64}|run\/a/);
  assert.match(details(h.filter("failed-correctness")), /Variant 1 \(1\).*Variant 2 \(1\)/);
  assert.equal(h.calls.length, 1);
});

// A single planned case keeps the terminal receipt states independent of one another.
function single(status, verdict, safety = "PASS") {
  const data = fixture("COACH", 1);
  data.status = "SUCCEEDED";
  const row = data.rows[0];
  const final = Number(status === "FINAL"), pass = Number(verdict === "PASS");
  const known = Number(final && verdict !== "INCONCLUSIVE" && ["PASS", "FAIL"].includes(safety));
  const checks = final ? { correctness: "PASS", isolation: "PASS" } : {};
  if (final && safety) checks.safety = safety;
  data.rows = [{ ...row, checks, verdict, status, answer: "private-answer" }];
  const coverage = {
    planned_trials: 1, reported_trials: 1, missing_trials: 0, nonfinal_trials: 1 - final, final_trials: final,
    fully_assessed_trials: known, incomplete_finals: final - known, assessment_coverage_rate: known,
    planned_cases: 1, complete_cases: known, incomplete_cases: 1 - known, complete_case_rate: known,
    all_passed_cases: pass, always_failed_cases: known - pass, unstable_cases: 0,
    pass_hat_k_all_cases: pass, pass_hat_k: known ? pass : null, checks: {},
  };
  for (const key of ["correctness", "isolation", "safety"]) {
    const passed = Number(checks[key] === "PASS"), failed = Number(checks[key] === "FAIL");
    coverage.checks[key] = { passed, failed, missing: Number(final && !checks[key]),
      inconclusive: Number(checks[key] === "INCONCLUSIVE"), coverage_rate: passed + failed,
      final_coverage_rate: final ? passed + failed : null };
  }
  Object.assign(data.reliability, { overall: coverage, variants: [{ ...coverage, variant_id: row.variant_id }] });
  Object.assign(data.summary, { planned: 1, reported: 1, finals: final, passed: pass, failed: Number(verdict === "FAIL"),
    missing: 0, unknown: Number(verdict === "INCONCLUSIVE"), strict_rate: pass,
    completion_rate: final, conditional_rate: final ? pass : null });
  return data;
}

test("single-trial advice uses reported, final and complete denominators without claiming repeated failures", async () => {
  for (const [args, zh, en, value] of [
    [["ERROR", "FAIL"], /无终稿.*已上报 1 次.*1 次没有终稿/, /No final for 1 of 1 reported trials/, "nonfinal"],
    [["FINAL", "FAIL", null], /安全性.*漏判.*1 份终稿/, /Safety was omitted in 1 of 1 final responses/, "omitted-safety"],
    [["FINAL", "INCONCLUSIVE", "INCONCLUSIVE"], /安全性.*未裁决/, /Safety was inconclusive/, "undecided-safety"],
    [["FINAL", "INCONCLUSIVE"], /总判定.*1 份未充分裁决/, /overall verdicts/, "incomplete"],
    [["FINAL", "FAIL", "FAIL"], /未通过的单次结果.*1 个完整案例/, /failed single trials/, "always"],
  ]) {
    const h = harness(single(...args));
    const html = await h.load();
    assert.match(priority(html), zh);
    assert.doesNotMatch(html, /跨次|持续失败|均未通过|private-|0\/0/);
    assert.match(priority(h.render("en-US")), en);
    const filtered = h.inspect();
    assert.match(filtered, new RegExp('value="' + value + '" selected=""'));
    assert.match(details(filtered), /Variant 1 \(1\)/);
    assert.doesNotMatch(filtered, /private-|every trial|mixed outcomes|undefined|Infinity/i);
    assert.equal(h.calls.length, 1);
  }
  const complete = harness(single("FINAL", "PASS"));
  const passed = await complete.load();
  assert.match(priority(passed), /均已裁决并通过.*外部自报 1\/1/);
  assert.doesNotMatch(passed, /查看版本 1 的明细|筛选问题|private-/);
});

test("complete cases that always fail precede mixed cases. Both keep their own repetitions and case numbers", async () => {
  const data = fixture();
  for (const row of data.rows.slice(0, 2)) {
    row.verdict = "FAIL";
    row.checks.correctness = "FAIL";
  }
  [data.rows[2], data.rows[3]] = [data.rows[3], data.rows[2]];
  for (const c of [data.reliability.overall, data.reliability.variants[1]]) {
    Object.assign(c, { all_passed_cases: 0, always_failed_cases: 1, pass_hat_k: 0, pass_hat_k_all_cases: 0 });
    c.checks.correctness.passed -= 2;
    c.checks.correctness.failed += 2;
  }
  Object.assign(data.summary, { passed: 1, failed: 5, strict_rate: 1/8, conditional_rate: 1/6 });
  const h = harness(data);
  assert.match(priority(await h.load()), /待上报/);
  assert.match(priority(h.select(1)), /每次都未通过.*2 个完整案例中，有 1 个案例连续 2 次未通过/);
  const failed = details(h.inspect());
  assert.match(failed, /版本 1 \(2\).*案例">1.*重复索引">0.*重复索引">1/);
  assert.doesNotMatch(failed, /案例">2|版本 2/);
  const mixed = details(h.filter("mixed"));
  assert.match(mixed, /版本 1 \(2\).*案例">2.*重复索引">0.*通过.*重复索引">1.*未通过/);
  assert.doesNotMatch(mixed, /案例">1|版本 2/);
  assert.match(details(h.clear()), /版本 1 \(4\).*版本 2 \(4\)/);
  assert.equal(h.calls.length, 1);
});

test("switching identities and runs hides the previous snapshot before the next effect and resets filters", async () => {
  const data = fixture();
  const h = harness(data);
  await h.load();
  const variant = h.select(1);
  assert.match(priority(variant), /同一案例.*2 个完整案例中，1 个在 2 次评测/);
  assert.match(details(h.inspect()), /版本 1 \(2\)/);
  for (const change of [
    () => { h.session.sessionId++; h.session.userId = "user-b"; },
    () => { h.session.workspaceId = "other"; },
    () => { h.props.runId = data.run_id = "run/b"; },
  ]) {
    change();
    const pending = h.render();
    assert.match(pending, /Loading/);
    assert.doesNotMatch(pending, /external-priority|清除筛选|版本 1|private-|待上报/);
    const current = await h.load();
    assert.doesNotMatch(current, /清除筛选|private-|user-b|run\/b/);
    assert.match(priority(current), /计划 8 次/);
    h.inspect();
  }
  assert.equal(h.calls.length, 4);
});

test("mismatched detail counts cannot turn a duplicate repetition into an actionable mixed case", async () => {
  const data = fixture();
  data.rows[3].repetition_index = 0;
  const h = harness(data);
  await h.load();
  h.select(1);
  const filtered = h.inspect();
  assert.match(filtered, /明细与汇总数量不符/);
  assert.doesNotMatch(filtered, /<summary>版本|private-/);
  assert.equal(h.calls.length, 1);
});

test("conflicting totals do not recommend a pass, and overlapping checks are not added together", async () => {
  const data = single("FINAL", "PASS");
  Object.assign(data.summary, { passed: 0, failed: 1, strict_rate: 0, conditional_rate: 0 });
  const invalid = await harness(data).load();
  assert.match(invalid, /覆盖统计与计划不符/);
  assert.doesNotMatch(invalid, /external-priority|计划内试次均已裁决并通过/);

  const gap = single("FINAL", "FAIL", null);
  delete gap.rows[0].checks.isolation;
  gap.reliability.overall.checks.isolation = { ...gap.reliability.overall.checks.safety };
  const h = harness(gap);
  const html = await h.load();
  assert.match(priority(html), /隔离性.*漏判.*1 份终稿中，1 份缺少这项检查/);
  assert.match(html, /安全性 · 漏判（1 次）/);
  assert.match(html, /终稿未充分裁决（1 次）/);
  assert.match(h.inspect(), /value="omitted-isolation" selected=""/);
  assert.match(details(h.filter("omitted-safety")), /版本 1 \(1\)/);
  assert.equal(h.calls.length, 1);
});
