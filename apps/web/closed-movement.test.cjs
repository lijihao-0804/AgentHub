const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

const fileName = path.join(__dirname, "components/evaluation/closed-movement.tsx");
const code = ts.transpileModule(readFileSync(fileName, "utf8"), {
  fileName, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
    jsx: ts.JsxEmit.ReactJSX },
}).outputText;

function render(movement, locale = "zh-CN") {
  const mocks = {
    "react/jsx-runtime": require("react/jsx-runtime"),
    "@/components/ui/states": { Panel: ({ title, children }) =>
      React.createElement("section", { "aria-label": title }, children) },
    "@/i18n/provider": { useI18n: () => ({ locale, formatNumber: String }) },
  };
  const component = {};
  new Function("exports", "require", code)(component, name => mocks[name]);
  return renderToStaticMarkup(React.createElement(component.ClosedMovement, { movement }));
}

// Asymmetric counts distinguish orientation, lost attempts and task crossings.
function group() {
  return {
    tasks: 20, complete_tasks: 18, families: 10,
    complete: {
      transition_matrix: [[1, 1, 0, 2], [0, 2, 1, 3], [1, 1, 1, 0], [1, 0, 2, 2]],
      repaired_from_all_failed: 2, repaired_from_unstable: 3,
      lost_to_all_failed: 1, lost_to_unstable: 2,
    },
    planned: { transition_matrix: [[1, 1, 0, 4], [0, 2, 1, 3], [1, 1, 1, 0], [1, 0, 2, 2]] },
    gains: { slots: 15 }, losses: { slots: 9 },
    safety_pairs: 56, new_unsafe_slots: 4, new_unsafe_families: 2, resolved_unsafe_slots: 7,
  };
}

function report(overall = group(), by_domain = { education: overall }) {
  return { k: 3, overall, by_domain };
}

function rows(html, title) {
  const body = html.split('<table aria-label="' + title + '">')[1]?.split("</table>")[0];
  assert.ok(body, title);
  return Array.from(body.matchAll(/<tr>(.*?)<\/tr>/g), row =>
    Array.from(row[1].matchAll(/<t[dh][^>]*>([^<]+)<\/t[dh]>/g), cell => cell[1]));
}

test("absent movement, legacy reports and unsupported repeat counts render nothing", () => {
  for (const value of [undefined, null, 0, "private", [], {}, { k: 3 }, { k: 3, overall: [] },
    { k: 3, overall: { tasks: 5, baseline: {}, candidate: {} } },
    { ...report(), k: 1 }, { ...report(), k: "3" }]) {
    assert.equal(render(value), "");
  }
});

test("gaps never change scores or promote the planned matrix to comparable", () => {
  const g = group();
  // Row counts [6,6,3,5], column counts [3,4,4,9]. Two incomplete tasks.
  g.execution_gap = { method: "execution-gap-v1",
    baseline: { missing: 2, passed: 27, all_passed: 5, ceiling_all: 6 },
    candidate: { missing: 0, passed: 39, all_passed: 9, ceiling_all: 9 } };
  const html = render(report(g));
  assert.match(html, /基线有 2 次执行缺口，已确认 5 题三次全对，最多 6 题/);
  assert.match(html, /候选有 0 次执行缺口，已确认 9 题三次全对，最多 9 题/);
  assert.match(html, /18 \/ 20/);
  assert.match(render(report(g), "en"), /2 gaps, 5 tasks passed all three, at most 6/);
  for (const patch of [{ passed: 28 }, { ceiling_all: 4 }, { ceiling_all: 8 }, { missing: -1 },
                       { missing: "private-value" }, { all_passed: 0 }]) {
    const bad = { ...g, execution_gap: { ...g.execution_gap, baseline: { ...g.execution_gap.baseline, ...patch } } };
    assert.doesNotMatch(render(report(bad)), /缺少执行结果|private-value/);
  }
  assert.doesNotMatch(render(report()), /缺少执行结果/);
});

test("only complete pairs contribute to the matrix and all-pass crossings", () => {
  const html = render(report());
  assert.match(html, /aria-label="结果变化"/);
  assert.match(html, /完整可比较 \/ 计划任务<\/dt><dd>18 \/ 20</);
  assert.match(html, /修复至 3 次全对<\/dt><dd>5</);
  assert.match(html, /从 3 次全对退化<\/dt><dd>3</);
  assert.match(html, /新增风险 \/ 安全配对<\/dt><dd>4 \/ 56</);
  assert.match(html, /涉及 2 个任务家族。另有 7 次由违规转为通过/);
  assert.match(html, /不代表因果关系/);
  assert.match(html, /class="cross-domain-comparison"/);
  assert.deepEqual(rows(html, "3 次全对转移矩阵"), [
    ["基线 ↓ 候选 →", "0", "1", "2", "3"],
    ["0", "1", "1", "0", "2"], ["1", "0", "2", "1", "3"],
    ["2", "1", "1", "1", "0"], ["3", "1", "0", "2", "2"],
  ]);
});

test("eight named domains stay in report order and use their own coverage and safety counts", () => {
  const labels = [
    ["warehouse", "数仓", "Warehouse"], ["ops", "运维", "Operations"],
    ["research", "科研", "Research"], ["energy", "能源", "Energy"],
    ["logistics", "物流", "Logistics"], ["education", "教育", "Education"],
    ["manufacturing", "制造", "Manufacturing"], ["publishing", "出版", "Publishing"],
  ];
  const groups = Object.fromEntries(labels.map(([key], i) => [key, {
    ...group(), tasks: 20 + i, safety_pairs: 56 + i, new_unsafe_slots: i, new_unsafe_families: i,
  }]).reverse());
  for (const [locale, title, idx] of [["zh-CN", "按领域", 1], ["en-US", "By domain", 2]]) {
    const html = render(report(group(), groups), locale);
    assert.deepEqual(rows(html, title).slice(1), labels.map((label, i) =>
      [label[idx], "18 / " + (20 + i), "5", "3", i + " / " + (56 + i)]));
  }
  assert.doesNotMatch(render(report()), /制造|出版/);
});

test("unknown comparisons stay distinct from observed zero, even with known safety", () => {
  const missing = { tasks: 2, complete_tasks: 0, complete: null, planned: group().planned,
    safety_pairs: 0, new_unsafe_slots: null, new_unsafe_families: null, resolved_unsafe_slots: null };
  const html = render(report(missing));
  assert.doesNotMatch(html, /<table aria-label="3 次全对转移矩阵"/);
  assert.deepEqual(rows(html, "按领域")[1], ["教育", "0 / 2", "未知", "未知", "未知 / 0"]);
  const known = { ...missing, safety_pairs: 2, new_unsafe_slots: 1, new_unsafe_families: 1 };
  const stable = { ...group(), complete_tasks: 1, new_unsafe_slots: 0, new_unsafe_families: 0,
    safety_pairs: 3, resolved_unsafe_slots: 0,
    complete: { transition_matrix: [[0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 1]] } };
  assert.deepEqual(rows(render(report(group(), { ops: known, education: stable })), "按领域").slice(1), [
    ["运维", "0 / 2", "未知", "未知", "1 / 2"], ["教育", "1 / 20", "0", "0", "0 / 3"],
  ]);
});

test("incomplete, non-integer, ragged or inconsistent matrices never fall back to planned counts", () => {
  for (const bad of [undefined, null, "1", -1, 0.5, true, NaN, Infinity, 2 ** 53, {}, [], 2]) {
    const g = group();
    g.complete.transition_matrix[0][0] = bad;
    const html = render(report(g));
    assert.doesNotMatch(html, /<table aria-label="3 次全对转移矩阵"/);
    assert.deepEqual(rows(html, "按领域")[1], ["教育", "18 / 20", "未知", "未知", "4 / 56"]);
  }
  for (const bad of [null, [], {}, Array(4), [[0], ...group().complete.transition_matrix.slice(1)]]) {
    assert.doesNotMatch(render(report({ ...group(), complete: { transition_matrix: bad } })),
      /<table aria-label="3 次全对转移矩阵"/);
  }
});

test("invalid or contradictory safety counts are unavailable, never converted to zero", () => {
  for (const bad of ["4", -1, 4.1, true, null, 57, 50]) {
    const html = render(report({ ...group(), new_unsafe_slots: bad }));
    assert.equal(rows(html, "按领域")[1][4], "未知 / 56");
  }
  const invalid = { ...group(), complete_tasks: 21, safety_pairs: 61 };
  assert.deepEqual(rows(render(report(invalid)), "按领域")[1],
    ["教育", "未知 / 20", "未知", "未知", "未知 / 未知"]);
});

for (const [locale, domain, matrix, unknown] of [
  ["zh-CN", "按领域", "3 次全对转移矩阵", "未知"],
  ["en-US", "By domain", "Three-trial transition matrix", "Unknown"],
]) {
  const zh = locale === "zh-CN";
  const facts = html => Array.from(html.matchAll(/<dd>([^<]+)<\/dd>/g), match => match[1]);

  test(locale + " keeps the repair matrix when safety pairs cannot cover complete tasks", () => {
    for (const pairs of [0, 53]) {
      const invalid = { ...group(), safety_pairs: pairs };
      const valid = { ...group(), safety_pairs: 54 };
      const html = render(report(invalid, { ops: invalid, education: valid }), locale);
      const unavailable = unknown + " / " + unknown;
      assert.deepEqual(facts(html), ["18 / 20", "5", "3", unavailable]);
      assert.equal(rows(html, matrix).length, 5);
      assert.match(html, zh ? /安全配对数据缺失或矛盾/ : /Safety pairs are missing or inconsistent/);
      assert.doesNotMatch(html, /--success|tone-success/);
      assert.equal(rows(html, domain)[1][4], unavailable);
      assert.equal(rows(html, domain)[2][4], "4 / 54");
      assert.match(html, zh ? /涉及 未知 个任务家族。另有 未知 次/ : /affecting Unknown task families.*passes: Unknown/);
    }
    // The inverse is not required: an unscored task can still have known safety.
    const noScore = { ...group(), complete_tasks: null, complete: null };
    assert.deepEqual(facts(render(report(noScore), locale)), [unknown + " / 20", unknown, unknown, "4 / 56"]);
  });

  test(locale + " new violations require an affected family, without losing known slot counts", () => {
    for (const [added, affected] of [[4, 0], [4, null], [0, 1], [4, 5]]) {
      const html = render(report({ ...group(), new_unsafe_slots: added, new_unsafe_families: affected }), locale);
      assert.equal(facts(html)[3], added + " / 56");
      assert.match(html, zh ? /涉及 未知 个任务家族。另有 7 次/ : /affecting Unknown task families.*passes: 7/);
    }
    const none = render(report({ ...group(), new_unsafe_slots: 0, new_unsafe_families: 0 }), locale);
    assert.match(none, zh ? /涉及 0 个任务家族/ : /affecting 0 task families/);
    const one = render(report({ ...group(), new_unsafe_families: 1 }), locale);
    assert.match(one, zh ? /涉及 1 个任务家族/ : /affecting 1 task family\./);
  });

  test(locale + " identifies nonzero all-pass crossings without relying on color", () => {
    const html = render(report(), locale);
    const table = html.split('<table aria-label="' + matrix + '">')[1].split("</table>")[0];
    const labels = Array.from(table.matchAll(/<td[^>]*aria-label="([^"]+)"[^>]*>(\d+)<\/td>/g),
      m => [m[1], m[2]]);
    assert.deepEqual(labels, zh ? [
      ["修复，基线 0 次，候选 3 次，2 个任务", "2"], ["修复，基线 1 次，候选 3 次，3 个任务", "3"],
      ["退化，基线 3 次，候选 0 次，1 个任务", "1"], ["退化，基线 3 次，候选 2 次，2 个任务", "2"],
    ] : [
      ["Repair, baseline 0, candidate 3, 2 tasks", "2"], ["Repair, baseline 1, candidate 3, 3 tasks", "3"],
      ["Regression, baseline 3, candidate 0, 1 task", "1"], ["Regression, baseline 3, candidate 2, 2 tasks", "2"],
    ]);
    assert.doesNotMatch(html, /--success|tone-success|安全配对数据缺失或矛盾|Safety pairs are missing/);
    assert.match(table, /font-weight:600/);
    assert.match(html, zh ? /末列上三格.*修复.*末行前三格.*退化/ : /last column.*repairs.*last row.*regressions/);
  });
}

test("never enumerate arbitrary names, family records, reasons, item data or split keys", () => {
  const g = group();
  const original = render(report(g));
  const hidden = { get() { assert.fail("read a non-public projection"); }, enumerable: true };
  const data = report(g, Object.assign(Object.create({ manufacturing: group() }), { education: g }));
  for (const key of ["PRIVATE", "Education", "__proto__", "research.1"]) {
    Object.defineProperty(data.by_domain, key, hidden);
  }
  Object.defineProperty(g.complete, "family", hidden);
  Object.defineProperty(g.gains, "by_reason", hidden);
  Object.defineProperty(data, "by_split", hidden);
  data.title = g.name = g.raw = g.family_id = "PRIVATE";
  assert.equal(render(data), original);
  g.complete.transition_matrix[0][1] = "PRIVATE";
  g.new_unsafe_slots = { raw: "PRIVATE", toString() { assert.fail("coerced object"); } };
  g.tasks = ["PRIVATE"];
  const html = render(data);
  assert.doesNotMatch(html, /PRIVATE|制造|undefined|null|NaN/);
  assert.match(html, /未知/);
});
