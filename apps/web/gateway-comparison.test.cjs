// Local synthetic responses only. Run with node --test apps/web/gateway-comparison.test.cjs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const { renderToStaticMarkup } = require("react-dom/server");

function load(file, imports) {
  const { outputText } = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  });
  const exports = {};
  new Function("exports", "require", outputText)(exports, name => imports[name] ?? require(name));
  return exports;
}

const run = "11111111-1111-1111-1111-111111111111";
const row = {
  run_id: run, variant_id: "22222222-2222-2222-2222-222222222222", parity: "unknown",
  cases: 2, mode: "mixed", content_n: 2, stream_n: 3, p95_ms: 107,
  connection_reused_n: 1, connection_n: 2,
  by_mode: [
    { mode: "off", stream_n: 1, content_n: 1, p95_ms: 3, correct: 1, graded: 1 },
    { mode: "low", stream_n: 2, content_n: 1, p95_ms: 110, reasoning_n: 2,
      reasoning_to_content_n: 1, reasoning_to_content_p50_ms: 0, reasoning_to_content_p95_ms: 0,
      connection_reused_n: 0, connection_n: 1, correct: 0, graded: 1 },
  ],
};

function panel(rows) {
  const api = load("lib/api/gateway-comparison.ts", { "@/lib/api/client": {} });
  const state = [];
  let index, select;
  const Table = load("app/evaluations/gateway-comparison/table.tsx", {
    "@/lib/api/gateway-comparison": api,
    "@/components/ui/select": { default: props => { select = props; return null; } },
    "@/i18n/provider": { useI18n: () => ({ locale: "zh-CN", formatNumber: String }) },
    "./comparison.module.css": { default: {} },
    react: { useState: initial => {
      const i = index++;
      return [state[i] ?? initial, next => { state[i] = next; }];
    } },
  }).default;
  return {
    select: () => select,
    render() {
      index = 0;
      select = undefined;
      const html = renderToStaticMarkup(Table({ data: { rows } }));
      return Object.fromEntries([...html.matchAll(/<th scope="row">(.*?)<\/th><td>(.*?)<\/td>/g)]
        .map(([, label, value]) => [label, value.replace(/<[^>]+>/g, "")]));
    },
  };
}

test("missing samples use streams, mode selection preserves real zeros and never borrows totals", () => {
  const table = panel([row]);
  const all = table.render();
  assert.equal(all["首正文缺测"], "1");
  assert.equal(all["复用 / 连接实测"], "1 / 2");
  assert.deepEqual(table.select().options.map(o => o.value), ["all", "off", "low"]);
  table.select().onChange("low");
  const low = table.render();
  assert.equal(low["首正文 P95"], "110 ms");
  assert.equal(low["首推理后缺测"], "1");
  assert.equal(low["首推理至首正文 P50 / P95（ms）"], "0 / 0");
  assert.equal(low["复用 / 连接实测"], "0 / 1");
  assert.equal(low["单档用例正确 / 已评分"], "0 / 1");
  table.select().onChange("off");
  const off = table.render();
  assert.equal(off["首正文缺测"], "0");
  assert.equal(off["复用 / 连接实测"], "—");
  assert.equal(off["首推理至首正文 P50 / P95（ms）"], "—");
});

test("legacy reports do not infer stream count from cases or availability from other variants", () => {
  const legacy = { ...row, stream_n: undefined, by_mode: undefined, content_n: 1 };
  const table = panel([legacy]);
  assert.equal(table.render()["首正文缺测"], "—");
  assert.equal(table.select(), undefined);
  const compared = panel([legacy, { ...row, variant_id: "33333333-3333-3333-3333-333333333333" }]);
  compared.render();
  compared.select().onChange("low");
  assert.equal(compared.render()["首正文 P95"], "—");
});

test("client accepts old rows and rejects arbitrary mode labels", async () => {
  const read = by_mode => load("lib/api/gateway-comparison.ts", {
    "@/lib/api/client": { apiRequest: async () => ({ rows: [{ ...row, by_mode }] }) },
  }).getGatewayComparison({ workspaceId: "demo" }, [run]);
  assert.equal((await read(undefined)).rows.length, 1);
  assert.equal((await read(row.by_mode)).rows[0].by_mode.length, 2);
  await assert.rejects(read([{ mode: "not-a-mode" }]), /Unexpected comparison response/);
});
