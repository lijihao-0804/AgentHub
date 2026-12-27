// Synthetic responses only. Drive the actual hooks, provider and pane handlers.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const tick = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function load(file, imports = {}, globals = {}) {
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
    fileName: file, compilerOptions: {
      target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const exports = {};
  new Function("exports", "require", ...Object.keys(globals), code)(
    exports, name => imports[name] ?? (name.startsWith("@/") ? {} : require(name)), ...Object.values(globals),
  );
  return exports;
}

function hooks() {
  const cells = [];
  let index, effects;
  const react = {
    ...React,
    useState(initial) {
      const i = index++;
      if (!(i in cells)) cells[i] = typeof initial === "function" ? initial() : initial;
      return [cells[i], next => { cells[i] = typeof next === "function" ? next(cells[i]) : next; }];
    },
    useRef(value) { return cells[index++] ??= { current: value }; },
    useMemo(fn, deps) {
      const i = index++;
      if (!cells[i] || deps.some((d, j) => d !== cells[i].deps[j])) cells[i] = { deps, value: fn() };
      return cells[i].value;
    },
    useCallback: (fn, deps) => react.useMemo(() => fn, deps),
    useEffect(fn, deps) {
      const i = index++;
      if (!cells[i] || !deps || deps.some((d, j) => d !== cells[i].deps[j])) {
        effects.push(() => {
          cells[i]?.cleanup?.();
          cells[i] = { deps, cleanup: fn() };
        });
      }
    },
  };
  return {
    react,
    render(fn) {
      index = 0;
      effects = [];
      const tree = fn();
      effects.forEach(effect => effect());
      return tree;
    },
    unmount() { cells.forEach(cell => cell?.cleanup?.()); },
  };
}

test("rotation keeps data, reload uses the new token and old workspace reads are aborted", async () => {
  const session = { workspaceId: "w", sessionId: 1, accessToken: "first", connected: true };
  const calls = [];
  const h = hooks();
  const client = load("lib/api/client.ts", {}, {
    fetch(url, init) {
      const pending = deferred();
      calls.push({ url, init, ...pending });
      return pending.promise;
    },
  });
  const imports = {
    react: h.react, "@/lib/api/client": client,
    "@/components/providers/session-provider": { useFrontendSession: () => session },
  };
  const { useWorkspaceData } = load("hooks/use-workspace-data.ts", imports);
  const { getThread } = load("lib/api/threads.ts", imports);
  const read = (key = "one", enabled = true) =>
    h.render(() => useWorkspaceData(auth => getThread(auth, key), key, { enabled }));
  read();
  calls[0].resolve(Response.json({ id: "one" }));
  await tick();
  session.accessToken = "renewed";
  const stable = read();
  assert.equal(calls.length, 1);
  assert.equal(stable.data.id, "one");
  assert.equal(stable.loading, false);
  stable.reload();
  read();
  assert.equal(calls[1].init.headers.Authorization, "Bearer renewed");
  read("two");
  assert.equal(calls[1].init.signal.aborted, true);
  read("two", false);
  assert.equal(calls[2].init.signal.aborted, true);
  read("two");
  calls[3].resolve(Response.json({ id: "two" }));
  calls[1].resolve(Response.json({ id: "obsolete" }));
  await tick();
  assert.equal(read("two").data.id, "two");
  session.workspaceId = "other";
  session.sessionId++;
  assert.equal(read("two").data, null);
  h.unmount();
  assert.equal(calls[4].init.signal.aborted, true);
});

test("two tabs serialize every cookie exchange, including failed logout and subsequent login", async () => {
  let tail = Promise.resolve();
  const names = [], calls = [];
  const locks = { request(name, task) {
    names.push(name);
    const result = tail.then(task);
    tail = result.catch(() => {});
    return result;
  } };
  function tab() {
    return load("lib/api/auth.ts", {
      "@/lib/api/client": { publicApiRequest(url) {
        const result = deferred();
        calls.push({ url, ...result });
        return result.promise;
      } },
    }, { navigator: { locks } });
  }
  const a = tab(), b = tab();
  const first = a.refresh();
  assert.equal(first, a.refresh());
  const logout = b.logout(), login = a.login({}), latest = a.refresh(), register = b.register({});
  for (const [i, action] of ["refresh", "logout", "login", "refresh", "register"].entries()) {
    await tick();
    assert.equal(calls.length, i + 1);
    assert.equal(calls[i].url, "/api/v1/auth/" + action);
    if (action === "logout") calls[i].reject(new Error("offline"));
    else calls[i].resolve({ user_id: String(i) });
  }
  await assert.rejects(logout, /offline/);
  await Promise.all([first, login, register]);
  assert.equal((await latest).user_id, "3");
  assert.equal(names.length, 5);
  assert.equal(new Set(names).size, 1);
});

test("failed logout keeps the signed-in session and schedules renewal again", async () => {
  const h = hooks(), timers = new Set();
  const events = new EventTarget();
  const globals = {
    window: events, document: events,
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
  };
  const client = load("lib/api/client.ts", {}, globals);
  let count = 0;
  const { FrontendSessionProvider } = load("components/providers/session-provider.tsx", {
    react: h.react, "@/lib/api/client": client,
    "@/lib/api/auth": {
      refresh: async () => ({ user_id: "me", access_token: "t" + ++count, expires_in: 900 }),
      logout: async () => { throw new Error("offline"); },
    },
    "@/lib/api/tenancy": {
      listOrganizations: async () => [], listWorkspaces: async () => [{ id: "w" }],
      getWorkspace: async () => ({ permissions: ["agent_run"] }),
    },
  }, globals);
  const session = () => h.render(() => FrontendSessionProvider({}).props.value);
  session();
  await tick();
  const current = session();
  assert.equal(timers.size, 1);
  await assert.rejects(current.signOut());
  assert.equal(session().status, "AUTHENTICATED");
  assert.ok(session().signOutError);
  assert.equal(timers.size, 1);
  [...timers][0]();
  await tick();
  assert.equal(session().accessToken, "t2");
  assert.equal(session().sessionId, current.sessionId);
  h.unmount();
  assert.equal(timers.size, 0);
});

function find(node, predicate) {
  if (Array.isArray(node)) return node.map(x => find(x, predicate)).find(Boolean);
  if (!React.isValidElement(node)) return;
  return predicate(node) ? node : find(node.props.children, predicate);
}

function transport(respond) {
  const requests = [], denied = [], downloads = [], started = [];
  const window = new EventTarget();
  window.addEventListener("agenthub:workspace-denied", event => denied.push(event.detail));
  const globals = {
    fetch: async (url, init) => {
      requests.push({ url, ...init });
      return respond(requests.length);
    },
    window,
    document: {
      createElement: () => ({ click() { downloads.push(this.download); }, remove() {} }),
      body: { appendChild() {} },
    },
  };
  const client = load("lib/api/client.ts", {}, globals);
  const imports = {
    "@/lib/api/client": client,
    "@/lib/research/profiles": { readResearchProfilePreference: () => "general" },
  };
  const runtime = load("lib/api/agent-runtime.ts", imports, globals);
  const artifacts = load("lib/api/artifacts.ts", imports, globals);
  const auth = { workspaceId: "w/1", accessToken: "old" };
  const controller = new AbortController();
  const options = {
    agentVersionId: "v", inputText: "hello", clientToken: "original", threadId: "t",
    runId: "run", afterSequence: 12, signal: controller.signal, onEvent() {},
    onStarted(id) { started.push(id); },
  };
  return {
    requests, denied, started, downloads, controller, client,
    run: () => runtime.streamAgentRun(auth, options),
    follow: () => runtime.followAgentRun(auth, options),
    turn: () => runtime.streamThreadTurn(auth, options),
    exportFile: () => artifacts.downloadArtifactExport(auth, "a", "md", controller.signal),
  };
}

for (const operation of ["run", "follow", "turn", "exportFile"]) {
  test(operation + " replays only a pre-body 401 once and reports 403 to the workspace", async () => {
    const h = transport(i => i === 1 ? Response.json({}, { status: 401 }) :
      new Response("", { headers: { "X-AgentHub-Run-Id": "accepted" } }));
    h.client.setTokenRefresher(async () => "new");
    await h[operation]();
    assert.equal(h.requests.length, 2);
    const [first, replay] = h.requests;
    assert.equal(first.headers.Authorization, "Bearer old");
    assert.equal(replay.headers.Authorization, "Bearer new");
    assert.equal(replay.body, first.body);
    assert.equal(replay.url, first.url);
    assert.equal(replay.signal, h.controller.signal);
    assert.equal(replay.method, first.method);
    assert.deepEqual(h.started, operation === "turn" ? ["accepted"] : []);
    assert.deepEqual(h.downloads, operation === "exportFile" ? ["artifact-a.md"] : []);
    if (operation === "turn") assert.equal(JSON.parse(replay.body).client_token, "original");
    if (operation === "follow") assert.match(replay.url, /after_sequence=12$/);
    for (const [status, attempts] of [[401, 2], [403, 1], [503, 1]]) {
      const failure = transport(() => Response.json({ error: { code: "CODE" } }, { status }));
      failure.client.setTokenRefresher(async () => "new");
      await assert.rejects(failure[operation](), { status, code: "CODE" });
      assert.deepEqual(failure.denied, status === 403 ? ["w%2F1"] : []);
      assert.equal(failure.requests.length, attempts);
      assert.deepEqual(failure.started, []);
      assert.deepEqual(failure.downloads, []);
    }
  });
}

test("Stop or account change while renewing cannot dispatch a second turn", async () => {
  for (const action of ["abort", "switch"]) {
    const h = transport(() => Response.json({}, { status: 401 }));
    const renewal = deferred();
    h.client.setTokenRefresher(() => renewal.promise);
    const pending = h.turn();
    await tick();
    if (action === "abort") h.controller.abort();
    else h.client.setTokenRefresher(async () => "other");
    renewal.resolve("new");
    await assert.rejects(pending, action === "abort" ? { name: "AbortError" } : { status: 401 });
    assert.equal(h.requests.length, 1);
  }
  const interrupted = transport(() => new Response(new ReadableStream({
    start(controller) { controller.error(new Error("lost stream")); },
  })));
  interrupted.client.setTokenRefresher(async () => "new");
  await assert.rejects(interrupted.turn(), /lost stream/);
  assert.equal(interrupted.requests.length, 1);
});

test("production headers cover all routes, Windows builds avoid standalone tracing", async () => {
  for (const platform of ["win32", "linux"]) {
    const config = load("next.config.ts", {}, {
      process: { platform, env: { NODE_ENV: "production", NEXT_PUBLIC_API_BASE_URL: "https://api.example.test/base" } },
    }).default;
    assert.equal(config.output, platform === "win32" ? undefined : "standalone");
    const [rule] = await config.headers();
    assert.equal(rule.source, "/:path*");
    const headers = Object.fromEntries(rule.headers.map(h => [h.key, h.value]));
    assert.equal(headers["X-Content-Type-Options"], "nosniff");
    assert.equal(headers["X-Frame-Options"], "DENY");
    const csp = headers["Content-Security-Policy"];
    assert.match(csp, /frame-ancestors 'none'/);
    assert.match(csp, /connect-src 'self' https:\/\/api\.example\.test$/);
    assert.doesNotMatch(csp, /unsafe-eval/);
  }
});

test("failed recovery and Stop clear the transient bubble without replacing the edited draft", async () => {
  const h = hooks(), calls = [];
  let reloads = 0;
  const imports = {
    react: h.react,
    "@/components/providers/session-provider": { useFrontendSession: () => ({
      workspaceId: "w", userId: "me", accessToken: "token", sessionId: 1,
      permissions: ["agent_run"], takeTaskDraft: () => "",
    }) },
    "@/lib/api/client": load("lib/api/client.ts"),
    "@/components/apps/turn-submission": load("components/apps/turn-submission.ts"),
    "@/components/ui/use-auto-scroll": { useAutoScroll: () => ({ following: true }) },
    "@/i18n/provider": { useI18n: () => ({ t: key => key }) },
    "@/lib/api/agent-runtime": {
      streamThreadTurn: (_, options) => {
        const result = deferred();
        calls.push({ ...options, ...result });
        options.onStarted("run");
        options.signal.addEventListener("abort", () => result.reject(options.signal.reason));
        return result.promise;
      },
      cancelAgentRun: async () => ({}),
    },
  };
  imports["@/hooks/use-workspace-data"] = load("hooks/use-workspace-data.ts", imports);
  const Pane = load("components/apps/app-conversation-pane.tsx", imports).default;
  const render = () => h.render(() => Pane({
    threadId: "thread", turns: { data: [], loaded: true, reload() { reloads++; } }, onTurnCompleted() {},
  }));
  const button = name => find(render(), n => n.type === "button" && n.props.children === "appThread.conversation." + name);
  const input = () => find(render(), n => n.type === "textarea").props;
  const edit = value => input().onChange({ target: { value }, currentTarget: { style: {}, scrollHeight: 20 } });
  edit("A");
  const first = find(render(), n => n.type === "form").props.onSubmit({ preventDefault() {} });
  calls[0].reject(new Error("offline"));
  await first;
  edit("B");
  button("recoverUncertain").props.onClick();
  calls[1].reject(new Error("lost again"));
  await tick();
  assert.equal(button("stop"), undefined);
  assert.equal(input().value, "B");
  assert.equal(input().disabled, false);
  button("recoverUncertain").props.onClick();
  button("stop").props.onClick();
  await tick();
  assert.equal(calls[2].signal.aborted, true);
  assert.equal(button("stop"), undefined);
  assert.equal(button("recoverUncertain"), undefined);
  assert.equal(find(render(), n => n.key === "pending"), undefined);
  assert.equal(input().value, "B");
  assert.equal(input().disabled, false);
  assert.equal(new Set(calls.map(c => c.clientToken)).size, 1);
  assert.ok(reloads > 0);
  h.unmount();
});
