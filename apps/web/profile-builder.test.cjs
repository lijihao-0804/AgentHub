// The production component and API adapter run with an in-memory transport.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");

const native = {
  key: "RESEARCH_QA", channel: "native", revision: "a".repeat(64),
  evidence: ["answer","emitted_citations"],
  scorers: [{ type: "CITATION_SET", role: "REQUIRED", version: "v1" }],
};
const catalog = [
  { ...native, key: "FACT_QA" }, native,
  { ...native, key: "CODE_AGENT", channel: "collector", evidence: ["artifact"] },
];
function mount({ save = async () => ({}), manager = true, recipe = "RESEARCH_QA", fetchCatalog = async () => catalog, zh = true } = {}) {
  const slots = [], sends = [], reads = [];
  let i, tree, effect, cleanup, refreshes = 0;
  const mocks = {
    "@/components/ui/select": "select",
    react: {
      ...React,
      useState(initial) {
        const n = i++;
        if (!(n in slots)) slots[n] = initial;
        return [slots[n], next => { slots[n] = typeof next === "function" ? next(slots[n]) : next; }];
      },
      useRef(initial) { return slots[i++] ??= { current: initial }; },
      useEffect(fn, deps) {
        const n = i++;
        if (!slots[n] || deps.some((v,j) => v !== slots[n][j])) { slots[n] = deps; effect = fn; }
      },
    },
    "@/lib/api/client": {
      toApiError: e => e,
      apiRequest(url, token, options) {
        if (options?.method === "POST") { sends.push({ url, token, ...options }); return save(); }
        reads.push({ url, ...options });
        return fetchCatalog();
      },
    },
  };
  function load(file) {
    const source = fs.readFileSync(path.join(__dirname,file),"utf8");
    const result = ts.transpileModule(source, { fileName: file, compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
    }});
    const exports = {};
    new Function("exports","require","window",result.outputText)(
      exports, name => mocks[name] ?? require(name),
      { location: { search: "?recipe=" + recipe + "&name=do-not-trust" } },
    );
    return exports;
  }
  mocks["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  const Builder = load("components/evaluation/profile-builder.tsx").default;
  function render() {
    i = 0;
    effect = undefined;
    tree = Builder({ zh, workspaceId: "demo/test", accessToken: "test", canManage: manager,
      onSaved: async () => { refreshes++; } });
    if (effect) { cleanup?.(); cleanup = effect(); }
  }
  function find(type, node = tree) {
    if (Array.isArray(node)) return node.map(el => el && find(type,el)).find(Boolean);
    if (!node?.props) return;
    if (node.type === type) return node.props;
    return node.props.children && find(type,node.props.children);
  }
  render();
  return {
    reads, sends, find, render, close: () => cleanup(), refreshes: () => refreshes,
    async ready() { await new Promise(resolve => setImmediate(resolve)); render(); },
    fill(text) { find("input").onChange({ target: { value: text } }); render(); },
    submit() { return find("form").onSubmit({ preventDefault() {} }); },
  };
}

test("recommended template is explicit, draft has a server revision, no publish request",async () => {
  const f = mount();
  await f.ready();
  assert.match(f.reads[0].url,/demo%2Ftest\/evaluation\/profile-catalog$/);
  assert.equal(f.find("select").value, native.key);
  assert.equal(f.find("input").value,"");
  f.fill("  project check ");
  await Promise.all([f.submit(),f.submit()]);
  f.render();
  assert.equal(f.sends.length,1);
  assert.match(f.sends[0].url,/demo%2Ftest\/evaluation\/profiles\/from-template$/);
  assert.deepEqual(f.sends[0].body,{ key:native.key, revision:native.revision, name:"project check" });
  assert.equal(f.refreshes(),1);
  assert.equal(f.find("input").value,"");
});

test("collectors and readers cannot create drafts", async () => {
  const f = mount({ zh:false });
  await f.ready();
  f.find("select").onChange("CODE_AGENT");
  f.render();
  assert.ok(!f.find("form"));
  const viewer=mount({ manager:false });
  await viewer.ready();
  assert.ok(!viewer.find("form"));
});

test("a collector recommendation opens its evidence requirements without offering a native draft", async () => {
  const f=mount({ recipe: "CODE_AGENT" });
  await f.ready();
  assert.equal(f.find("select").value, "CODE_AGENT");
  assert.ok(!f.find("form"));
  assert.equal(f.sends.length, 0);
});

test("late save cannot refresh another session and stale catalog requests are retired", async () => {
  let finish;
  const f=mount({ save: () => new Promise(resolve => { finish=resolve; }) });
  await f.ready();
  f.fill("Draft");
  const submitted=f.submit();
  f.close();
  finish({});
  await submitted;
  assert.equal(f.refreshes(),0);
  assert.ok(f.reads[0].signal.aborted);
});

for (const code of ["EVALUATION_RECIPE_CHANGED","TIMEOUT"]) {
  test("stale or uncertain save blocks automatic resubmission " + code,async () => {
    const f=mount({ save: async () => { throw { code }; } });
    await f.ready();
    f.fill("name");
    await f.submit();
    f.render();
    assert.ok(f.find("input").disabled);
    await f.submit();
    assert.equal(f.sends.length,1);
  });
}
