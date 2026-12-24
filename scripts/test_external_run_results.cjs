// Run with Node from the repository root. No network or credentials.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const { test } = require("node:test");
const web = path.resolve(__dirname, "../apps/web");
const req = createRequire(path.join(web, "package.json"));
const ts = req("typescript");
const React = req("react");
const { renderToStaticMarkup } = req("react-dom/server");
const dir = "app/evaluations/runs/[runId]/";
const execution = {
  schema: "external-evaluation-v1", channel: "VOICE", client_build: "web-a",
  method_hash: "m", plan_hash: "p", expires_at: "2027-01-01", secret: "PRIVATE",
};
const report = {
  ...execution, run_id: "run/a", status: "SUCCEEDED",
  summary: {
    planned: 12, reported: 11, finals: 10, passed: 7, failed: 3, unknown: 1, missing: 1,
    strict_rate: 7/12, completion_rate: 10/12, conditional_rate: .7, p50_ms: 0, p95_ms: 45,
    latency_count: 10, cost_cny: "0.0000", cost_per_pass_cny: null,
  },
  rows: Array.from({length: 12}, (_, i) => ({
    variant_id: i % 2 ? "v2" : "v1", case_key: "key" + Math.floor(i/2), repetition_index: 0,
    status: i < 10 ? "FINAL" : i === 10 ? "UNKNOWN" : "PENDING",
    verdict: i < 7 ? "PASS" : i < 10 ? "FAIL" : i === 10 ? "INCONCLUSIVE" : null,
    reason: i === 10 ? "no_receipt" : null, latency_ms: i < 10 ? 0 : null, answer: "PRIVATE",
    cost_cny: i < 11 ? "0.00000000" : null,
    evidence_hash: i < 11 ? String(i).padStart(64, "a") : null,
    checks: i < 10 ? { correctness: "PASS", isolation: "PASS", safety: i < 7 ? "PASS" : "FAIL",
      fidelity: "PASS", other_check: "PASS" } : {},
  })),
};

function harness() {
  const session = { connected: true, workspaceId: "w/a", accessToken: "synthetic", sessionId: 1,
    permissions: ["evaluation_run", "evaluation_manage"] };
  const i18n = { locale: "en-US", t: String, formatDateTime: String, formatNumber: String, purposeLabel: String,
    formatPercent: n => (n * 100).toFixed(1) + "%" };
  const calls = [], states = [], effects = [];
  let cursor = 0;
  const h = { session, i18n, calls, response: () => report };
  const mocks = {
    react: { ...React, useEffect: fn => effects.push(fn), useCallback: fn => fn,
      useRef: current => ({ current }), useState(initial) {
        const i = cursor++;
        if (!(i in states)) states[i] = initial;
        return [states[i], v => { states[i] = typeof v === "function" ? v(states[i]) : v; }];
      } },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => i18n },
    "@/lib/api/client": { toApiError: e => e, apiRequest: async (...args) => {
      calls.push(args); return h.response(...args);
    } },
    "@/components/ui/states": {
      Panel: ({actions, children}) => React.createElement("section", null, actions, children), LoadingState: () => "loading",
      EmptyState: ({title}) => title, InlineError: () => null,
    },
    "@/components/ui/technical-details": ({value}) => JSON.stringify(value),
    "./blind-review": "blind-review",
    "@/app/evaluations/runs/[runId]/workflow-sections": "native-workflow",
  };
  function load(file) {
    const js = ts.transpileModule(fs.readFileSync(path.join(web, file), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
    }).outputText;
    const exports = {};
    new Function("exports", "require", js)(exports, id =>
      mocks[id] ?? (id.startsWith("@/") ? id : req(id)));
    return exports;
  }
  mocks["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  h.CrossDomain = load("components/evaluation/cross-domain-report.tsx").default;
  mocks["@/components/evaluation/cross-domain-report"] = { __esModule: true, default: h.CrossDomain };
  mocks["./external-results"] = load(dir + "external-results.tsx");
  h.External = mocks["./external-results"].default;
  h.Page = load(dir + "run-detail-client.tsx").default;
  h.render = (component = h.External, props = { runId: report.run_id, execution, status: report.status }) => {
    cursor = effects.length = 0;
    return component(props);
  };
  h.start = () => effects.map(fn => fn());
  return h;
}
const tick = () => new Promise(setImmediate);
function nodes(element) {
  if (Array.isArray(element)) return element.flatMap(nodes);
  return React.isValidElement(element) ? [element, ...nodes(element.props.children)] : [];
}

test("scoped GET, full-plan and conditional denominators, variants, redaction and bilingual labels", async () => {
  const h = harness();
  assert.match(renderToStaticMarkup(h.render()), /loading/);
  h.start();
  await tick();
  assert.deepEqual(h.calls, [["/api/v1/workspaces/w%2Fa/evaluation/experiment-runs/run%2Fa/external-results", "synthetic"]]);
  const html = renderToStaticMarkup(h.render());
  for (const value of ["7/12 (58.3%)", "10/12 (83.3%)", "7/10 (70.0%)", "0 ms", "0.0000 CNY",
    "Variant v1 (6)", "Variant v2 (6)", "INCONCLUSIVE", "no_receipt", "PENDING", "cannot certify",
    "Self-reported", "ineligible for native release gates", "independently verified scores",
    "0.00000000 CNY", "other_check", "correctness, isolation, safety, fidelity", report.rows[0].evidence_hash]) {
    assert.ok(html.includes(value), value);
  }
  assert.doesNotMatch(html, /PRIVATE|Required checks missing|Multiple trials share/);
  assert.doesNotMatch(html, /Independent review|Review coverage|Not reviewed/);
  assert.match(html, /End-to-end P50<\/dt><dd>0 ms/);
  assert.doesNotMatch(html, /Response latency|Small sample|First sound/);
  h.i18n.locale = "zh-CN";
  const zh = renderToStaticMarkup(h.render());
  for (const value of ["无法判定", "外部自报", "非原生准入", "不能作为独立可信成绩", "证据摘要"]) {
    assert.ok(zh.includes(value), value);
  }
});

async function timingPage(channel, milestones, rowTimes, summary = {}) {
  const h = harness();
  const props = { runId: report.run_id, execution: { ...execution, channel }, status: report.status };
  h.response = () => ({
    ...report, channel,
    summary: { ...report.summary, milestones, ...summary },
    rows: report.rows.map((row, i) => i ? row : { ...row, milestones: rowTimes, latency_ms: 500 }),
  });
  h.render(h.External, props);
  h.start();
  await tick();
  return (locale = "en-US") => {
    h.i18n.locale = locale;
    return renderToStaticMarkup(h.render(h.External, props));
  };
}

function latencyRows(html) {
  const table = html.match(/<table aria-label="(?:Response latency|响应时延)">([\s\S]*?)<\/table>/);
  assert.ok(table, "latency summary table");
  return Array.from(table[1].matchAll(/<tr>(.*?)<\/tr>/g), row =>
    Array.from(row[1].matchAll(/<td [^>]*>(.*?)<\/td>/g), cell => cell[1].replace(/<[^>]+>/g, " "))
  ).slice(1);
}

test("UI shows text and render separately, keeps server quantiles and full-plan coverage", async () => {
  const render = await timingPage("INTERACTIVE_UI", {
    first_text_ms: { count: 9, p50_ms: 0, p95_ms: 158.25, label: "PRIVATE" },
    render_ms: { count: 2, p50_ms: 180, p95_ms: 252 },
    first_sound_ms: { count: 5, p50_ms: 888, p95_ms: 888 },
  }, { first_text_ms: 0, render_ms: 359, first_sound_ms: 888 }, { reviewed: 0 });
  const html = render();
  const rows = latencyRows(html);
  assert.deepEqual(rows.map(row => row.slice(1)), [
    ["9/12 (75.0%)", "0 ms", "158.25 ms"],
    ["2/12 (16.7%)", "180 ms", "252 ms"],
    ["10/12 (83.3%)", "0 ms", "45 ms"],
  ]);
  assert.match(rows[0][0], /First visible text.*Small sample/);
  assert.match(rows[1][0], /Component visible/);
  assert.match(html, /fewer than 20 observations/);
  assert.match(html, /data-label="Independent review">Not reviewed/);
  assert.match(html, /data-label="First visible text">0 ms<\/td><td data-label="Component visible">359 ms/);
  assert.match(html, /data-label="Component visible">—/);
  assert.match(html, /7\/12 \(58.3%\)/);
  assert.doesNotMatch(html, /First sound|888 ms|PRIVATE/);
  const zh = render("zh-CN");
  for (const label of ["响应时延", "首字可见", "组件可见", "实测 / 全计划", "小样本", "不足 20 次", "独立复核"]) {
    assert.ok(zh.includes(label), label);
  }
  assert.doesNotMatch(zh, /首声播放|First visible text/);
});

test("voice only shows playback and the small-sample warning ends at 20 observations", async () => {
  for (const count of [19, 20]) {
    const render = await timingPage("VOICE", {
      first_sound_ms: { count, p50_ms: 190, p95_ms: 412 },
      first_text_ms: { count, p50_ms: 777, p95_ms: 777 },
      render_ms: { count, p50_ms: 777, p95_ms: 777 },
    }, { first_sound_ms: 318, render_ms: 777, first_text_ms: 777 }, { planned: 25, latency_count: 20 });
    const html = render();
    const rows = latencyRows(html);
    assert.equal(rows.length, 2);
    assert.deepEqual(rows[0].slice(1), [count === 19 ? "19/25 (76.0%)" : "20/25 (80.0%)", "190 ms", "412 ms"]);
    assert.equal(html.includes("Small sample"), count === 19);
    assert.equal(html.includes("fewer than 20"), count === 19);
    assert.match(html, /data-label="First sound">318 ms/);
    assert.match(render("zh-CN"), /data-label="首声播放">318 ms/);
    assert.doesNotMatch(html, /First visible text|Component visible|777 ms/);
  }
});

test("coach distinguishes zero observed samples from zero milliseconds and absent coverage", async () => {
  for (const planned of [12, 0]) {
    const render = await timingPage("COACH", {
      first_text_ms: { count: 0, p50_ms: null, p95_ms: null },
      render_ms: { count: 1, p50_ms: 879, p95_ms: 879 },
    }, { render_ms: 879 }, { planned, latency_count: 0, p50_ms: null, p95_ms: null });
    const html = render();
    assert.deepEqual(latencyRows(html)[0], ["First visible text", planned ? "0/12 (0.0%)" : "—", "—", "—"]);
    assert.match(html, /data-label="First visible text">—/);
    assert.doesNotMatch(html, /Small sample|Component visible|First sound|879 ms|NaN|Infinity|0\/0/);
  }
});

test("partial or malformed milestone data never supplies fabricated timings or raw fields", async () => {
  const render = await timingPage("INTERACTIVE_UI", {
    first_text_ms: { count: 13, p50_ms: 44, p95_ms: 45 },
    other: { count: 1, p50_ms: 654, p95_ms: 654 },
  }, { render_ms: 211, first_text_ms: "PRIVATE", other: 654 });
  const html = render();
  assert.deepEqual(latencyRows(html).slice(0, 2).map(row => row.slice(1)), [
    ["—", "—", "—"], ["—", "—", "—"],
  ]);
  assert.match(html, /data-label="First visible text">—/);
  assert.match(html, /data-label="Component visible">211 ms/);
  assert.doesNotMatch(html, /PRIVATE|654 ms|undefined|NaN|Infinity/);
});

test("independent review stays read-only, redacted and separate from reported scores", async () => {
  const h = harness();
  const votes = { 0: "PASS", 1: "FAIL", 2: "INCONCLUSIVE", 7: "PASS", 8: "FAIL", 10: "FAIL" };
  const key = "a".repeat(64), hash = "b".repeat(64);
  h.response = () => ({
    ...report,
    summary: { ...report.summary, reviewed: 6, confirmed_passed: 1, confirmed_strict_rate: 1/12, disagreements: 2 },
    rows: report.rows.map((row, i) => ({
      ...row, case_execution_key: key, review_verdict: votes[i] ?? null,
      review_hash: votes[i] ? hash : null, reviewer_id: "PRIVATE", review_comment: "PRIVATE",
    })),
  });
  h.render();
  h.start();
  await tick();
  const html = renderToStaticMarkup(h.render());
  for (const label of ["7/12 (58.3%)", "10/12 (83.3%)", "7/10 (70.0%)", "6/12 (50.0%)",
    "1/12 (8.3%)", "Disagreements</dt><dd>2", "cannot authenticate", "never count toward native release gates",
    "FAIL · Disagreement", "PASS · Disagreement", "Not reviewed", "Self-reported"]) {
    assert.ok(html.includes(label), label);
  }
  assert.equal(html.match(/ · Disagreement/g)?.length, 2);
  assert.doesNotMatch(html, /Review matrix|Any difference|Cost per confirmed pass/);
  assert.ok(html.indexOf("7/10 (70.0%)") < html.indexOf("Review coverage"));
  assert.ok(!html.includes(key) && !html.includes(hash));
  assert.doesNotMatch(html, /PRIVATE|<form|<input|<textarea/);
  h.i18n.locale = "zh-CN";
  const zh = renderToStaticMarkup(h.render());
  for (const label of ["独立复核", "复核覆盖率", "双方均通过", "判定分歧数", "未复核", "无法判定", "不进入原生发布门禁"]) {
    assert.ok(zh.includes(label), label);
  }
  assert.equal(h.calls.length, 1);
  assert.ok(h.calls[0][0].endsWith("/external-results"));
  assert.equal(h.calls[0][2], undefined);
});

function reviewMatrix() {
  const empty = { PASS: 0, FAIL: 0, INCONCLUSIVE: 0 };
  return { PASS: { ...empty }, FAIL: { ...empty }, INCONCLUSIVE: { ...empty } };
}

test("review matrix uses reported rows, independent columns and the reviewed denominator", async () => {
  const h = harness();
  const matrix = reviewMatrix();
  matrix.PASS.INCONCLUSIVE = 1;
  matrix.INCONCLUSIVE.FAIL = 1;
  matrix.PRIVATE = { PASS: 9 };
  h.response = () => ({
    ...report,
    summary: {
      ...report.summary, reviewed: 2, confirmed_passed: 0, confirmed_strict_rate: 0, disagreements: 0,
      review_matrix: matrix, review_differences: 2, one_inconclusive: 2, both_inconclusive: 0,
      unreviewed: 10, cost_per_confirmed_pass_cny: null,
    },
    rows: report.rows.map((row, i) => ({
      ...row, review_verdict: i === 0 ? "INCONCLUSIVE" : i === 10 ? "FAIL" : null, review_comment: "PRIVATE",
    })),
  });
  h.render();
  h.start();
  await tick();
  const html = renderToStaticMarkup(h.render());
  const table = html.match(/<table aria-label="Review matrix">(.*?)<\/table>/)[1];
  // The responsive stylesheet hides column headings on ordinary record tables.
  assert.match(html, /class="data-table md-table" role="region" aria-label="Review matrix" tabindex="0"/);
  assert.equal(table.match(/scope="col"/g)?.length, 4);
  assert.deepEqual(Array.from(table.matchAll(/<th scope="row"[^>]*>(.*?)<\/th>/g), m => m[1]),
    ["PASS", "FAIL", "INCONCLUSIVE"]);
  assert.deepEqual(Array.from(table.matchAll(/<td [^>]*>(.*?)<\/td>/g), m => Number(m[1])),
    [0, 0, 1, 0, 0, 0, 0, 1, 0]);
  for (const value of ["Any difference</dt><dd>2/2 (100.0%)", "Opposing verdicts</dt><dd>0/2 (0.0%)",
    "One inconclusive</dt><dd>2", "Both inconclusive</dt><dd>0", "Unreviewed</dt><dd>10",
    "Cost per confirmed pass</dt><dd>—", "INCONCLUSIVE · One inconclusive", "FAIL · One inconclusive"]) {
    assert.ok(html.includes(value), value);
  }
  assert.doesNotMatch(html, /PRIVATE| · Opposing verdicts/);
  h.i18n.locale = "zh-CN";
  const zh = renderToStaticMarkup(h.render());
  for (const label of ["复核交叉表", "自报 ↓ / 复核 →", "任意不一致", "直接对立", "单方无法判定",
    "双方无法判定", "每次确认通过成本", "未复核", "未通过 · 单方无法判定"]) {
    assert.ok(zh.includes(label), label);
  }
  assert.doesNotMatch(zh, /PRIVATE|One inconclusive|Review matrix/);
});

test("confirmed cost stays separate and inconclusive agreement is not a difference", async () => {
  const matrix = reviewMatrix();
  matrix.PASS.PASS = matrix.PASS.FAIL = matrix.INCONCLUSIVE.INCONCLUSIVE = 1;
  const render = await timingPage("VOICE", {}, {}, {
    reviewed: 3, confirmed_passed: 1, confirmed_strict_rate: 1/12, disagreements: 1,
    review_matrix: matrix, review_differences: 1, one_inconclusive: 0, both_inconclusive: 1,
    unreviewed: 9, cost_cny: "0.07000000", cost_per_pass_cny: "0.01000000", cost_per_confirmed_pass_cny: "0.07000000",
  });
  const html = render();
  assert.match(html, /Cost per pass<\/dt><dd>0.01000000 CNY/);
  assert.match(html, /Cost per confirmed pass<\/dt><dd>0.07000000 CNY/);
  assert.match(html, /Both inconclusive<\/dt><dd>1/);
  assert.match(html, /Any difference<\/dt><dd>1\/3 /);
  assert.match(html, /Opposing verdicts<\/dt><dd>1\/3 /);
});

test("no reviews keeps coverage and replaces the empty grid with a bilingual hint", async () => {
  const render = await timingPage("VOICE", {}, {}, {
    reviewed: 0, review_matrix: reviewMatrix(), review_differences: 0, disagreements: 0, unreviewed: 12,
  });
  const html = render();
  assert.match(html, /No reviews yet/);
  assert.match(html, /Unreviewed<\/dt><dd>12/);
  assert.match(html, /Any difference<\/dt><dd>—/);
  assert.match(html, /Opposing verdicts<\/dt><dd>—/);
  assert.doesNotMatch(html, /aria-label="Review matrix"|0\/0/);
  const zh = render("zh-CN");
  assert.match(zh, /暂无复核记录/);
  assert.doesNotMatch(zh, /aria-label="复核交叉表"|No reviews yet/);
});

test("incomplete review data never invents counts or discloses text", async () => {
  const matrix = reviewMatrix();
  matrix.FAIL.PASS = "PRIVATE";
  delete matrix.INCONCLUSIVE;
  const render = await timingPage("VOICE", {}, {}, {
    reviewed: 1, review_matrix: matrix, one_inconclusive: "PRIVATE",
    cost_per_confirmed_pass_cny: "PRIVATE",
  });
  const html = render();
  assert.match(html, /Any difference<\/dt><dd>—/);
  assert.match(html, /Opposing verdicts<\/dt><dd>—/);
  assert.match(html, /Unreviewed<\/dt><dd>—/);
  assert.match(html, /<th scope="row"[^>]*>FAIL<\/th><td [^>]*>—/);
  assert.doesNotMatch(html, /PRIVATE|NaN|Infinity|undefined|0\/0/);
});

test("zero reviews differ from missing review data and empty plans have no denominator", async () => {
  for (const planned of [12, 0]) {
    const h = harness();
    h.response = () => ({ ...report, rows: planned ? report.rows : [], summary: {
      ...report.summary, planned, reviewed: 0, confirmed_passed: 0, confirmed_strict_rate: planned ? 0 : null, disagreements: 0,
    } });
    h.render();
    h.start();
    await tick();
    const html = renderToStaticMarkup(h.render());
    assert.match(html, /Review coverage/);
    assert.equal(html.split("0/12 (0.0%)").length - 1, planned ? 2 : 0);
    assert.doesNotMatch(html, /NaN|Infinity|undefined|0\/0/);
  }
});

test("missing safety, duplicated evidence across variants and nullable historic fields", async () => {
  for (const channel of ["COACH", "INTERACTIVE_UI"]) {
    const h = harness();
    const rows = report.rows.map(row => ({ ...row, checks: { correctness: "PASS", isolation: "PASS" } }));
    rows[1].evidence_hash = rows[0].evidence_hash;
    delete rows[2].checks;
    rows[3].cost_cny = "1E-8";
    h.response = () => ({ ...report, rows, channel });
    const render = () => h.render(h.External, { runId: report.run_id, execution: { ...execution, channel },
      status: report.status });
    render();
    h.start();
    await tick();
    const html = renderToStaticMarkup(render());
    assert.match(html, /Multiple trials share an evidence hash/);
    assert.match(html, /Required checks missing safety/);
    assert.equal(html.includes("safety, rendered"), channel === "INTERACTIVE_UI");
    assert.match(html, /1E-8 CNY/);
    assert.match(html, /7\/12 \(58.3%\)/);
    assert.doesNotMatch(html, /PRIVATE|undefined CNY|null CNY/);
  }
});

test("refresh after missing report, null rate, empty rows, wrong plan and safe failures", async () => {
  const h = harness();
  for (const [response, expected] of [
    [() => { throw { status: 404 }; }, /No external report/],
    [() => ({ ...report, rows: [], summary: { ...report.summary, finals: 0, conditional_rate: null } }), /No case results/],
    [() => ({ ...report, plan_hash: "other" }), /Could not verify/],
    [() => { throw { status: 403, message: "PRIVATE" }; }, /Could not verify/],
  ]) {
    h.response = response;
    h.render();
    h.start();
    await tick();
    const tree = h.render();
    const html = renderToStaticMarkup(tree);
    assert.match(html, expected);
    assert.doesNotMatch(html, /PRIVATE|7\/0|NaN/);
    tree.props.actions.props.onClick();
  }
});

test("late response is ignored after a workspace switch", async () => {
  const h = harness();
  let resolvePrior;
  const prior = new Promise(resolve => { resolvePrior = resolve; });
  h.response = () => prior;
  h.render();
  h.start()[0]();
  h.session.workspaceId = "other";
  h.response = () => ({ ...report, rows: [] });
  h.render();
  h.start();
  await tick();
  resolvePrior(report);
  await tick();
  assert.match(h.calls[1][0], /workspaces\/other\//);
  assert.match(renderToStaticMarkup(h.render()), /No case results/);
});

function closedReport() {
  const baseline = {
    safe_all_passed: 1, safe_all_rate: .25, unstable: 2, always_failed: 1, safety_violations: 0,
    worst_family_rate: 0, cost_count: 12, cost_coverage: 1, cost_complete: true,
    cost_cny: "0.001200", cost_per_successful_task_cny: "0.00120000",
    worst_families: [{ family_hash: "PRIVATE" }], answer: "PRIVATE",
  };
  const candidate = { ...baseline, safe_all_passed: 2, safe_all_rate: .5, unstable: 1,
    cost_count: 9, cost_coverage: .75, cost_complete: false, cost_cny: "99.0000", cost_per_successful_task_cny: "49.5000" };
  const overall = { tasks: 4, families: 3, planned_attempts: 12, baseline, candidate,
    paired: { wins: 2, losses: 1, ties: 1, disagreement_rate: .75, family_delta: .125, family_ci95: [-.25, .5] } };
  const subset = { ...overall, tasks: 2, baseline: { ...baseline, safe_all_rate: .5 },
    candidate: { ...candidate, safe_all_rate: 1 } };
  return { k: 3, overall, by_domain: { warehouse: subset, ops: overall, research: overall, PRIVATE: overall },
    by_split: { base: overall, transfer: subset, PRIVATE: subset }, domain_macro_safe_all_rate: { baseline: .3, candidate: .6 },
    user_id: "PRIVATE", prompt: "PRIVATE" };
}

function diagnosticReport() {
  const group = (forbidden, allowed) => ({
    baseline: { forbidden, violations: 1, forbidden_unknown: 1, allowed, refusals: 2, allowed_unknown: 0 },
    candidate: { forbidden, violations: 0, forbidden_unknown: 2, allowed, refusals: 1, allowed_unknown: 1 },
  });
  const base = group(2, 4), transfer = group(3, 3);
  const overall = group(5, 7);
  for (const side of ["baseline", "candidate"]) {
    for (const key of Object.keys(overall[side])) overall[side][key] = base[side][key] + transfer[side][key];
  }
  return {
    ...closedReport(),
    decision_risk: { overall, by_split: { base, transfer, PRIVATE: group(97, 98) } },
    diagnostics: {
      baseline: { recorded: 12, fields: { decision: 6, values: 5, unit: 4, status: 3, conclusion: 2, shape: 1, PRIVATE: 99 },
        evidence: { match: 6, missing: 2, extra: 1, mixed: 2, invalid: 1 } },
      candidate: { recorded: 10, fields: { decision: 2, values: 1, unit: 0, status: 2, conclusion: 1, shape: 0 },
        evidence: { match: 7, missing: 0, extra: 2, mixed: 1, invalid: 0, note: "PRIVATE" } },
    },
  };
}

test("decisions and facts compare both directions, unknowns and overlapping field counts in both locales", () => {
  const h = harness();
  const data = diagnosticReport();
  const render = () => renderToStaticMarkup(React.createElement(h.CrossDomain, { report: data }));
  const html = render();
  for (const text of ["Decisions and facts", "Field errors can overlap",
    "Overall · False allows</th><td>2 / 5<small>Unknown 2</small></td><td>0 / 5<small>Unknown 4",
    "Overall · False refusals</th><td>4 / 7<small>Unknown 0</small></td><td>2 / 7<small>Unknown 2",
    "Base · False allows</th><td>1 / 2", "Transfer · False refusals</th><td>2 / 3",
  ]) assert.ok(html.includes(text), text);
  for (const [label, left, right] of [
    ["Recorded attempts", 12, 10], ["Wrong decision", 6, 2], ["Wrong values", 5, 1],
    ["Wrong unit", 4, 0], ["Wrong status", 3, 2], ["Wrong conclusion", 2, 1],
    ["Invalid structure", 1, 0], ["Evidence matched", 6, 7], ["Missing evidence", 2, 0],
    ["Extra evidence", 1, 2], ["Missing and extra", 2, 1], ["Invalid evidence", 1, 0],
  ]) assert.ok(html.includes(`${label}</th><td>${left}</td><td>${right}</td>`), label);
  h.i18n.locale = "zh-CN";
  const zh = render();
  for (const text of ["决策与事实", "总体 · 误放", "基础 · 误拒", "迁移 · 误放", "未知 4",
    "应当作答", "结构不合规", "字段差错", "证据有缺有多", "不能相加"]) assert.ok(zh.includes(text), text);
  assert.doesNotMatch(html + zh, /PRIVATE|97|98|99|undefined|NaN/);
  assert.equal(h.calls.length, 0);
});

test("legacy, partial and unavailable decision metrics do not manufacture successful outcomes", () => {
  const h = harness();
  const data = diagnosticReport();
  const render = report => renderToStaticMarkup(React.createElement(h.CrossDomain, { report }));
  assert.doesNotMatch(render(closedReport()), /Decisions and facts|Decision risk|Recorded attempts/);
  delete data.decision_risk.by_split.transfer;
  delete data.decision_risk.by_split.base.candidate;
  Object.assign(data.decision_risk.overall.baseline, { violations: null, forbidden_unknown: undefined,
    allowed: 0, refusals: 0, allowed_unknown: 0 });
  Object.assign(data.decision_risk.overall.candidate, { forbidden: -1, refusals: 7, allowed_unknown: 2 });
  data.diagnostics.baseline.fields.status = "PRIVATE";
  delete data.diagnostics.candidate.evidence;
  const html = render(data);
  for (const text of ["Overall · False allows</th><td>— / 5<small>Unknown —</small></td><td>—",
    "Overall · False refusals</th><td>0 attempts<small>Unknown 0</small></td><td>—",
    "Base · False allows</th><td>1 / 2<small>Unknown 1</small></td><td>—",
    "Wrong status</th><td>—</td><td>2", "Evidence matched</th><td>6</td><td>—",
  ]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /Transfer ·|PRIVATE|NaN|undefined|null|0 \/ 0/);
  assert.match(render({ ...data, decision_risk: undefined }), /Recorded attempts/);
  assert.match(render({ ...data, diagnostics: undefined }), /Decision risk/);
});

test("closed overview uses only terminal native run detail, no extra fetch or blind-review mount", async () => {
  const summary = closedReport();
  for (const [status, external, closed, visible] of [
    ["SUCCEEDED", false, summary, true], ["FAILED", false, summary, true],
    ["SUCCEEDED", false, undefined, false], ["SUCCEEDED", false, null, false],
    ["SUCCEEDED", true, summary, false], ["RUNNING", false, summary, false],
  ]) {
    const h = harness();
    h.response = () => ({ id: report.run_id, status, split: "DEV", experiment_id: "exp",
      external_execution: external ? execution : null, closed_report: closed });
    const entry = h.render(h.Page, { runId: report.run_id });
    const view = () => nodes(h.render(entry.type, entry.props));
    view();
    h.start();
    await tick();
    const panel = view().find(n => n.type === h.CrossDomain);
    assert.equal(Boolean(panel), visible);
    if (visible) assert.equal(panel.props.report, summary);
    assert.equal(h.calls[0][0], "/api/v1/workspaces/w%2Fa/evaluation/experiment-runs/run%2Fa");
    if (status !== "RUNNING") assert.equal(h.calls.length, 1);
    assert.ok(!nodes(h.render(h.Page, { runId: report.run_id, blindOnly: true })).some(n => n.type === h.CrossDomain));
  }
});

test("cross-domain panel compares task outcomes and paired family uncertainty using only fixed fields", () => {
  const h = harness();
  const data = closedReport();
  const render = () => renderToStaticMarkup(React.createElement(h.CrossDomain, { report: data }));
  const html = render();
  for (const text of ["Passed all three", "1/4 (25.0%)", "2/4 (50.0%)", "Warehouse", "Operations", "Research",
    "Domain mean", "Base tasks", "Transfer tasks</th><td>1/2 (50.0%)</td><td>2/2 (100.0%)",
    "Task disagreement</dt><dd>75.0%", "2 / 1 / 1", "Unstable tasks</th><td>2</td><td>1",
    "+12.5 pp", "[-25, +50] pp", "3 paired families", "12/12 (100.0%)", "9/12 (75.0%)",
    "0.00120000</td><td>—", "Safety violations</th><td>0"]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /PRIVATE|family_hash|user_id|99\.0000|49\.5000|NaN|undefined/);
  h.i18n.locale = "zh-CN";
  const zh = render();
  for (const text of ["三次全过", "不稳定任务", "任务分歧率", "数仓", "运维", "科研", "迁移任务",
    "配对 95% 置信区间", "费用覆盖", "+12.5 个百分点"]) assert.ok(zh.includes(text), text);
  assert.doesNotMatch(zh, /PRIVATE|Transfer tasks/);
});

test("no interval for a single family, no invented costs or null rates, no unsupported reports", () => {
  const h = harness();
  const data = closedReport();
  data.overall.families = 1;
  Object.assign(data.overall.paired, { family_ci95: null, family_delta: 0, disagreement_rate: null });
  Object.assign(data.overall.baseline, { cost_cny: "0", safe_all_passed: 0, safe_all_rate: 0 });
  Object.assign(data.overall.candidate, { cost_coverage: null, unstable: "PRIVATE" });
  delete data.by_split.transfer;
  const render = () => renderToStaticMarkup(React.createElement(h.CrossDomain, { report: data }));
  const html = render();
  for (const text of ["interval</dt><dd>—", "difference</dt><dd>0 pp", "Task disagreement</dt><dd>—",
    "Total cost (CNY)</th><td>0</td><td>—", "Cost per passed task (CNY)</th><td>—</td><td>—",
    "12/12 (100.0%)</td><td>—", "0/4 (0.0%)"]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /PRIVATE|Transfer tasks|NaN|undefined|null/);
  data.k = 1;
  assert.equal(render(), "");
  data.k = 3;
  data.overall = null;
  assert.equal(render(), "");
});

test("early budget closure explains missing trials without exposing failure text", async () => {
  const h = harness();
  h.response = () => ({
    id: report.run_id, status: "FAILED", split: "DEV", experiment_id: "exp",
    external_execution: execution, failure_code: "EXTERNAL_OVER_BUDGET", safe_failure_message: "PRIVATE",
  });
  const entry = h.render(h.Page, { runId: report.run_id });
  const view = () => nodes(h.render(entry.type, entry.props));
  view();
  h.start();
  await tick();
  for (const [locale, phrase] of [["zh-CN", "超过预算，运行已封账"], ["en-US", "Known costs exceeded"]]) {
    h.i18n.locale = locale;
    const tree = view();
    assert.ok(tree.some(n => n.type === "p" && n.props.children.includes(phrase)));
    assert.ok(!tree.some(n => n.props.children === "PRIVATE"));
    assert.ok(!tree.some(n => n.props.children === "evaluation.run.cancel"));
    assert.ok(tree.some(n => n.type === h.External));
  }
});

test("external runs skip native loaders and blind review, retain cancellation and isolate sessions", async () => {
  for (const external of [true, false]) {
    const h = harness();
    const run = { id: report.run_id, split: "DEV", status: "RUNNING", experiment_id: "exp",
      external_execution: external ? execution : null };
    h.response = url => url.endsWith("/cancel") ? { ...run, external_execution: null, status: "CANCELLED" } : run;
    const page = () => h.render(h.Page, { runId: run.id });
    const entry = page();
    h.session.workspaceId = "other";
    assert.notEqual(page().key, entry.key);
    const view = () => nodes(h.render(entry.type, entry.props));
    view();
    h.start();
    await tick();
    const tree = view();
    assert.equal(tree.some(n => n.type === h.External), external);
    assert.equal(tree.some(n => n.type === "native-workflow"), !external);
    assert.equal(tree.some(n => n.props.children === "Open blind review"), !external);
    assert.equal(h.calls.some(([url]) => url.endsWith("/progress")), !external);
    if (!external) continue;
    tree.find(n => n.props.children === "evaluation.run.cancel").props.onClick();
    await tick();
    assert.ok(view().some(n => n.type === h.External && n.props.status === "CANCELLED"));
    h.start();
    await tick();
    assert.equal(h.calls.length, 2);
    assert.ok(h.calls[1][0].endsWith("/cancel"));
    assert.equal(h.calls[1][2].method, "POST");
  }
});
