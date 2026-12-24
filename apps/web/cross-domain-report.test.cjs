const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

const fileName = path.join(__dirname, "components/evaluation/cross-domain-report.tsx");
const code = ts.transpileModule(readFileSync(fileName, "utf8"), {
  fileName, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
    jsx: ts.JsxEmit.ReactJSX },
}).outputText;

function render(by_domain, locale = "en-US") {
  const mocks = {
    "react/jsx-runtime": require("react/jsx-runtime"),
    "@/components/ui/states": { Panel: ({ children }) => children },
    "@/i18n/provider": { useI18n: () => ({ locale, formatNumber: String,
      formatPercent: value => Math.round(value * 100) + "%" }) },
  };
  const component = {};
  new Function("exports", "require", code)(component, name => mocks[name]);
  const report = { k: 3, overall: group(1), by_domain,
    domain_macro_safe_all_rate: { baseline: 0.37, candidate: 0.63 } };
  return renderToStaticMarkup(React.createElement(component.default, { report }));
}

function group(n, tasks = 10) {
  const arm = passed => ({ safe_all_passed: passed, safe_all_rate: passed / tasks });
  return { tasks, baseline: arm(n), candidate: arm(n + 1), paired: {} };
}

const domains = [
  ["warehouse", "Warehouse", "数仓"], ["ops", "Operations", "运维"], ["research", "Research", "科研"],
  ["energy", "Energy", "能源"], ["logistics", "Logistics", "物流"], ["education", "Education", "教育"],
  ["manufacturing", "Manufacturing", "制造"], ["publishing", "Publishing", "出版"],
];

test("eight bilingual domain rows use their own denominators and preserve server macro values", () => {
  const groups = Object.fromEntries(domains.map(([key], i) => [key, group(i, 10 + i)]).reverse());
  for (const [locale, column] of [["en-US", 1], ["zh-CN", 2]]) {
    const html = render(groups, locale);
    let last = -1;
    for (const [i, labels] of domains.entries()) {
      const cell = n => `<td>${n}/${10 + i} (${Math.round(n / (10 + i) * 100)}%)</td>`;
      const row = labels[column] + "</th>" + cell(i) + cell(i + 1);
      assert.ok(html.indexOf(row) > last, row);
      last = html.indexOf(row);
    }
    assert.match(html, /<td>37%<\/td><td>63%<\/td>/);
  }
});

test("historical six-domain reports keep their rows and do not invent the two new domains", () => {
  const six = Object.fromEntries(domains.slice(0, 6).map(([key]) => [key, group(3)]));
  for (const [locale, column] of [["en-US", 1], ["zh-CN", 2]]) {
    const html = render(six, locale);
    for (const labels of domains.slice(0, 6)) assert.ok(html.includes(labels[column] + "</th>"));
    assert.doesNotMatch(html, /Manufacturing|Publishing|制造|出版/);
    assert.match(html, /<td>37%<\/td><td>63%<\/td>/);
  }
});

test("new domains are independent and missing arms stay unavailable", () => {
  const partial = render({ publishing: { ...group(0, 5), candidate: null } }, "zh-CN");
  assert.ok(partial.includes("出版</th><td>0/5 (0%)</td><td>—</td>"));
  assert.doesNotMatch(partial, /制造/);
  const single = render({ manufacturing: { ...group(2, 4), baseline: null } });
  assert.ok(single.includes("Manufacturing</th><td>—</td><td>3/4 (75%)</td>"));
  assert.doesNotMatch(single, /Publishing/);
});

test("legacy and partial reports omit absent and unknown domains without reading their contents", () => {
  const legacy = Object.fromEntries(domains.slice(0, 3).map(([key]) => [key, group(2)]));
  const original = render(legacy);
  assert.doesNotMatch(original, /Energy|Logistics|Education/);
  for (const key of ["PRIVATE", "Energy", "energy.extra", "__proto__"]) {
    Object.defineProperty(legacy, key, { enumerable: true, get() { assert.fail("read unknown domain"); } });
  }
  assert.equal(render(legacy), original);
  const partial = render({ logistics: { ...group(4), candidate: null } });
  assert.match(partial, /Logistics<\/th><td>4\/10 \(40%\)<\/td><td>—<\/td>/);
  assert.doesNotMatch(partial, /Warehouse|Operations|Research|Energy|Education/);
});
