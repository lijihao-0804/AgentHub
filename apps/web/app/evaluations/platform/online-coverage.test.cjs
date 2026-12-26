const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const ts = require("typescript");
const { renderToStaticMarkup } = require("react-dom/server");

const counts = { eligible: 12, sampled: 0, dispatched: 4, judgeable: null, lost: 3, failed: 2 };
const report = {
  window_start: "2026-01-01T00:00:00Z", window_end: "2026-01-02T00:00:00Z",
  ordinary: null, coach: counts, voice: counts, ui: counts, basis: { detail: "private" },
};
const policies = [
  { id: "a/b", name: "Published", status: "PUBLISHED" },
  { id: "b", name: "Draft", status: "DRAFT" },
];

// Run the production event handlers. Completion deliberately ignores abort so
// a late response exercises the component's own stale-request check.
function fixture(locale = "zh-CN") {
  const calls = [], slots = [];
  let cursor, cleanup, controls, button;
  const mocks = {
    react: {
      useState(initial) {
        const i = cursor++;
        if (!(i in slots)) slots[i] = initial;
        return [slots[i], next => { slots[i] = next; }];
      },
      useRef(initial) { return slots[cursor++] ??= { current: initial }; },
      useEffect(effect) { cleanup ??= effect(); },
    },
    "@/components/providers/session-provider": {
      useFrontendSession: () => ({ workspaceId: "w/1", accessToken: "synthetic" }),
    },
    "@/i18n/provider": { useI18n: () => ({ locale, formatDateTime: String }) },
    "@/components/ui/select": { default: props => { controls = props; return null; } },
    "./online-coverage.module.css": { default: {} },
    "@/lib/api/client": {
      isRecord: value => value !== null && typeof value === "object",
      apiRequest: (url, token, { signal }) => new Promise((resolve, reject) => {
        calls.push({ url, token, signal, resolve, reject });
      }),
    },
  };
  const fileName = "online-coverage.tsx";
  const code = ts.transpileModule(readFileSync(join(__dirname, fileName), "utf8"), {
    fileName, compilerOptions: {
      target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const exports = {};
  new Function("exports", "require", code)(exports, key => mocks[key] ?? require(key));
  const render = () => {
    cursor = 0;
    const view = exports.default({ policies });
    button = view.props.children[0].props.children.find(child => child.type === "button");
    return renderToStaticMarkup(view);
  };
  render();
  return { calls, render, select: () => controls, click: () => button.props.onClick(), close: () => cleanup() };
}

test("explicit load, published choices only, no policy, zero vs unknown and no total", async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const ui = fixture(locale);
    assert.equal(ui.calls.length, 0);
    assert.deepEqual(ui.select().options.map(p => p.value), ["", "a/b"]);
    const pending = ui.click();
    await ui.click();
    assert.equal(ui.calls.length, 1);
    const [call] = ui.calls;
    assert.equal(call.url, "/api/v1/workspaces/w%2F1/evaluation/online-coverage?hours=24");
    assert.equal(call.token, "synthetic");
    call.resolve(report);
    await pending;
    const html = ui.render();
    assert.equal(html.match(/scope="row"/g).length, 4);
    assert.equal(html.match(/>0<\/td>/g).length, 3);
    assert.equal(html.split(locale === "zh-CN" ? "未知" : "Unknown").length - 1, 9);
    assert.doesNotMatch(html, /private|Draft|synthetic/);
    assert.match(html, locale === "zh-CN" ? /请勿相加/ : /part of Coach/);
  }
});

test("selection cancels prior load, late results cannot overwrite, failed refresh clears data", async () => {
  const ui = fixture();
  const first = ui.click();
  ui.select().onChange("a/b");
  assert.ok(ui.calls[0].signal.aborted);
  ui.render();
  const second = ui.click();
  assert.match(ui.calls[1].url, /hours=24&policy_id=a%2Fb$/);
  ui.calls[1].resolve({ ...report, ordinary: { ...counts, eligible: 567 } });
  await second;
  ui.calls[0].resolve(report);
  await first;
  assert.match(ui.render(), />567</);
  const retry = ui.click();
  assert.doesNotMatch(ui.render(), /<table/);
  ui.calls[2].reject({ status: 403, message: "private" });
  await retry;
  const html = ui.render();
  assert.match(html, /role="alert"/);
  assert.doesNotMatch(html, /<table|private|567/);
});

test("invalid counts fail closed and unmount aborts a session's request", async () => {
  const ui = fixture();
  const load = ui.click();
  ui.calls[0].resolve({ ...report, ui: { ...counts, lost: -1 } });
  await load;
  assert.match(ui.render(), /role="alert"/);
  const late = ui.click();
  ui.close();
  assert.ok(ui.calls[1].signal.aborted);
  ui.calls[1].resolve(report);
  await late;
  assert.doesNotMatch(ui.render(), /<table/);
});

test("platform clears coverage on access changes and permits an empty policy list", () => {
  const session = { workspaceId: "test", userId: "one", sessionId: 1, connected: true };
  const data = { policies: [], profiles: [], online: [], environments: [], calibration: [] };
  let first;
  function Coverage() {}
  const mocks = {
    react: {
      useState(initial) { const value = first ? data : initial; first = false; return [value, () => {}]; },
      useEffect() {}, useCallback: fn => fn, useRef: current => ({ current }),
    },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale: "en-US", t: String }) },
    "./online-inbox-api": { canUseInbox: () => false },
    "./online-coverage": { default: Coverage },
  };
  const code = ts.transpileModule(readFileSync(join(__dirname, "page.tsx"), "utf8"), {
    fileName: "page.tsx", compilerOptions: {
      target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const exports = {};
  new Function("exports", "require", code)(exports, key => mocks[key] ?? (key.startsWith("react") ? require(key) : {}));
  function find(node) {
    if (Array.isArray(node)) return node.map(find).find(Boolean);
    if (node?.type === Coverage) return node;
    if (node?.props) return find(node.props.children);
  }
  function render(permissions) {
    session.permissions = permissions;
    first = true;
    const page = exports.default();
    return find(page.type());
  }
  const read = ["workspace_read", "evaluation_read"];
  const managed = render([...read, "evaluation_manage"]);
  assert.deepEqual(managed.props.policies, []);
  assert.notEqual(render(read).key, managed.key);
  assert.equal(render(["workspace_read"]), undefined);
  assert.equal(render(null), undefined);
  const oldKey = exports.default().key;
  session.sessionId++;
  assert.notEqual(exports.default().key, oldKey);
});
