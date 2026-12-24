const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const test = require("node:test");
const ts = require("typescript");

function load(file, mocks) {
  const source = readFileSync(__dirname + "/" + file, "utf8");
  const code = ts.transpileModule(source, { compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  }}).outputText;
  const out = {};
  new Function("exports", "require", code)(out, key =>
    key === "react/jsx-runtime" ? require(key) : mocks[key] ?? { default: key });
  return out;
}

function nodes(tree) {
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  return tree?.props ? [tree, ...nodes(tree.props.children)] : [];
}

for (const strict of [false, true]) {
  test("dataset publish confirmation, strict=" + strict, async () => {
    const state = [], posts = [];
    let index, mount;
    const apiRequest = async (url, token, options) => {
      if (!options) return { status: "DRAFT", items: [] };
      posts.push([url, options]);
      return { status: "PUBLISHED" };
    };
    const evaluation = load("lib/api/evaluation.ts", { "@/lib/api/client": { apiRequest } });
    const page = load("app/evaluations/datasets/[datasetId]/versions/[versionId]/version-detail-client.tsx", {
      "@/lib/api/evaluation": evaluation,
      "@/components/evaluation/hash-value": { InlineConfirm: "confirm" },
      "@/components/providers/session-provider": { useFrontendSession: () => ({
        connected: true, workspaceId: "w/1", permissions: ["evaluation_manage"],
      }) },
      "@/i18n/provider": { useI18n: () => ({ t: String, formatDateTime: String, locale: "zh-CN" }) },
      react: {
        useCallback: fn => fn,
        useEffect: fn => { mount = fn; },
        useRef: value => state[index++] ??= { current: value },
        useState(value) {
          const i = index++;
          if (!(i in state)) state[i] = value;
          return [state[i], next => { state[i] = typeof next === "function" ? next(state[i]) : next; }];
        },
      },
    }).default;
    function find(type) {
      index = 0;
      return nodes(page({ datasetId: "d/2", versionId: "v/3" })).find(n => n.type === type)?.props;
    }
    assert.equal(find("input"), undefined);
    await mount();
    find("button").onClick();
    assert.equal(find("input").checked, false);
    find("input").onChange({ currentTarget: { checked: true } });
    find("confirm").onCancel();
    find("button").onClick();
    assert.equal(find("input").checked, false);
    if (strict) find("input").onChange({ currentTarget: { checked: true } });
    find("confirm").onConfirm();
    assert.equal(find("input").disabled, true);
    await Promise.resolve();
    const path = "/api/v1/workspaces/w%2F1/evaluation/datasets/d%2F2/versions/v%2F3/publish";
    assert.deepEqual(posts, [[path + (strict ? "?strict=true" : ""), { method: "POST", body: {} }]]);
    assert.equal(find("input"), undefined);
    assert.equal(find("button"), undefined);
  });
}
