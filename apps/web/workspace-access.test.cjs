// Offline only. Exercise the provider and transport without a DOM or a server.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

function load(file, imports, fetch, window) {
  const { outputText } = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
    fileName: file,
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  });
  const exports = {};
  new Function("require", "exports", "fetch", "window", outputText)(id => imports[id] ?? require(id), exports, fetch, window);
  return exports;
}

const tick = () => new Promise(resolve => setImmediate(resolve));

test("a forbidden thread requests revalidation but a denied permission probe cannot loop", async () => {
  const events = new EventTarget();
  const denied = [];
  events.addEventListener("agenthub:workspace-denied", event => denied.push(event.detail));
  const client = load("lib/api/client.ts", {}, async () => Response.json({}, { status: 403 }), events);
  for (const path of ["/api/v1/workspaces/w/threads/t", "/api/v1/workspaces/w"]) {
    await assert.rejects(client.apiRequest(path, "fixture"), { status: 403 });
  }
  assert.deepEqual(denied, ["w"]);
});

test("a changed grant resets the shell, pending draft and outstanding GET, even with the same token", async () => {
  const requests = [];
  const client = load("lib/api/client.ts", {}, (_, options) => {
    assert.equal(options.cache, "no-store");
    return new Promise(resolve => requests.push(body => resolve(Response.json(body))));
  });
  const state = [], refs = [], effects = [];
  let s, r;
  const react = {
    ...require("react"),
    useState(value) {
      const i = s++;
      if (!(i in state)) state[i] = value;
      return [state[i], v => { state[i] = typeof v === "function" ? v(state[i]) : v; }];
    },
    useRef: value => refs[r++] ??= { current: value },
    useEffect: fn => effects.push(fn),
    useCallback: fn => fn,
    useMemo: fn => fn(),
  };
  const imports = { react, "@/lib/api/client": client };
  imports["@/lib/api/tenancy"] = {
    ...load("lib/api/tenancy.ts", imports),
    listOrganizations: async () => [],
    listWorkspaces: async () => [{ id: "w" }],
  };
  imports["@/lib/api/auth"] = { login: async () => ({ user_id: "u", access_token: "fixture" }) };
  const { FrontendSessionProvider } = load("components/providers/session-provider.tsx", imports);
  function render() {
    s = r = effects.length = 0;
    return FrontendSessionProvider({}).props.value;
  }
  const probe = () => effects.find(fn => fn.toString().includes("getWorkspace"))();
  await render().signIn({});
  render();
  probe();
  requests.shift()({ permissions: ["agent_run", "read"] });
  await tick();
  const original = render();
  original.queueTaskDraft("dest", "private");
  probe();
  requests.shift()({ permissions: ["read", "agent_run"] });
  await tick();
  assert.equal(render().sessionId, original.sessionId);
  assert.equal(render().takeTaskDraft("dest"), "private");
  original.queueTaskDraft("dest", "private");
  const read = () => client.apiRequest("/api/v1/workspaces/w/threads/t", "fixture");
  const old = read();
  const completeOld = requests.shift();
  probe();
  const stale = requests.shift();
  probe();
  requests.shift()({ permissions: ["read"] });
  await tick();
  stale({ permissions: ["agent_run", "read"] });
  await tick();
  const restricted = render();
  assert.deepEqual(restricted.permissions, ["read"]);
  assert.equal(restricted.sessionId, original.sessionId + 1);
  assert.equal(restricted.takeTaskDraft("dest"), "");
  const fresh = read();
  assert.equal(requests.length, 1);
  completeOld("private");
  requests.shift()("redacted");
  assert.equal(await old, "private");
  assert.equal(await fresh, "redacted");
  probe();
  requests.shift()({});
  await tick();
  assert.equal(render().permissionsFailed, true);
  assert.equal(render().sessionId, restricted.sessionId + 1);
});

test("late export bytes after unmount cannot initiate a download", async () => {
  const controller = new AbortController();
  const { downloadArtifactExport } = load("lib/api/artifacts.ts", {
    "@/lib/api/client": { apiBaseUrl: "" }, "@/lib/api/tenancy": {},
  }, async (_, init) => {
    assert.equal(init.cache, "no-store");
    assert.equal(init.signal, controller.signal);
    return { ok: true, blob: async () => { controller.abort(); return new Blob(["private"]); } };
  });
  await assert.rejects(downloadArtifactExport(
    { workspaceId: "w", accessToken: "fixture" }, "a", "md", controller.signal,
  ), { name: "AbortError" });
});
