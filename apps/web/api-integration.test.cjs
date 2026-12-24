// Run with node --test apps/web/api-integration.test.cjs. No server or browser required.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");

function load(file, mocks = {}, globals = {}) {
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  const resolve = name => mocks[name] ?? (name.startsWith("@/") || name === "next/link" ? {} : require(name));
  new Function("exports", "require", ...Object.keys(globals), code)(exports, resolve, ...Object.values(globals));
  return exports;
}

const auth = { workspaceId: "w/a", accessToken: "token" };
const client = load("lib/api/client.ts");
const api = (name, apiRequest) => load("lib/api/" + name + ".ts", {
  "@/lib/api/client": { ...client, apiRequest },
});

function view(file, mocks, globals) {
  let index, effect;
  const state = [];
  const imports = {
    react: {
      useEffect: fn => { effect = fn; },
      useCallback: fn => fn,
      useRef: value => {
        const i = index++;
        return state[i] ??= { current: value };
      },
      useState: value => {
        const i = index++;
        if (!(i in state)) state[i] = typeof value === "function" ? value() : value;
        return [state[i], next => { state[i] = typeof next === "function" ? next(state[i]) : next; }];
      },
    },
    "@/lib/api/client": client,
    "@/components/providers/session-provider": { useFrontendSession: () => ({
      ...auth, connected: true, permissions: ["approve_action", "evaluation_manage"],
    }) },
    "@/i18n/provider": { useI18n: () => ({ locale: "en-US", t: key => key }) },
    ...mocks,
  };
  imports["@/hooks/use-approval-votes"] = load("hooks/use-approval-votes.ts", imports);
  const component = load(file, imports, globals).default;
  return {
    render(props) { index = 0; return component(props); },
    mount() { return effect(); },
  };
}

function nodes(tree) {
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  return tree?.props ? [tree, ...nodes(tree.props.children)] : [tree];
}

// Drive the run page and its keyed action through the real evaluation client.
// Only the transport, session and hook scheduler are synthetic.
const profile = { id: "aa111111-0000-4000-8000-000000000001", revision: 7, status: "PUBLISHED" };
const nextProfile = { ...profile, id: "aa111111-0000-4000-8000-000000000002", revision: 8 };
const tick = () => new Promise(setImmediate);
function rescoreView(locale = "en-US") {
  const session = { ...auth, userId: "manager", sessionId: 1, connected: true, permissions: ["evaluation_manage"] };
  const h = { session, runId: "r/1", options: [profile], gets: [], posts: [], reply: { id: "s1", state: "COMPLETED", revision: 2 } };
  const evaluation = api("evaluation", async (url, token, options) => {
    if (url.endsWith("/profiles")) {
      h.gets.push({ url, signal: options.signal });
      if (h.options instanceof Error) throw h.options;
      return h.options;
    }
    if (options?.method === "POST") {
      h.posts.push({ url, token, ...options });
      if (h.reply instanceof Error) throw h.reply;
      return h.reply;
    }
    if (url.endsWith("/evidence-assessments")) return [{ id: "evidence", dimensions: {} }];
    if (url.includes("/experiments/")) return { variants: [] };
    return { id: h.runId, workspace_id: session.workspaceId, experiment_id: "experiment", status: "SUCCEEDED", ...h.source };
  });
  const layers = {};
  let hooks, index;
  function effect(fn, deps) {
    const i = index++, old = hooks[i];
    if (old && deps.every((d, n) => Object.is(d, old.deps[n]))) return;
    old?.cleanup?.();
    hooks[i] = { deps, cleanup: fn() };
  }
  function draw(name, element) {
    if (!element || layers[name]?.key !== element.key) {
      layers[name]?.state.forEach(item => item?.cleanup?.());
      layers[name] = { key: element?.key, state: [] };
    }
    hooks = layers[name].state;
    index = 0;
    return element?.type(element.props);
  }
  const select = load("components/ui/select.tsx").default;
  const Page = load("app/evaluations/runs/[runId]/run-detail-client.tsx", {
    react: {
      useEffect: effect, useLayoutEffect: effect, useCallback: fn => fn,
      useRef: value => hooks[index++] ??= { current: value },
      useState(initial) {
        const state = hooks, i = index++;
        if (!(i in state)) state[i] = initial;
        return [state[i], value => { state[i] = value; }];
      },
    },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale, t: String, purposeLabel: String }) },
    "@/lib/api/client": client, "@/lib/api/evaluation": evaluation,
    "@/components/ui/select": { default: select }, "@/components/ui/states": { InlineError: () => null },
    "./blind-review": {}, "./external-results": {},
  }).default;
  h.render = () => {
    const page = draw("page", Page({ runId: h.runId }));
    const action = nodes(page).find(n => n?.props?.actions)?.props.actions;
    const controls = draw("controls", action);
    return {
      select: nodes(controls).find(n => n?.type === select)?.props,
      submit: nodes(controls).find(n => n?.type === "button")?.props,
      html: require("react-dom/server").renderToStaticMarkup(controls ?? null),
      text: nodes(page).filter(n => typeof n === "string").join(" "),
    };
  };
  h.open = async () => {
    for (let i = 0; i < 3; i++) { h.render(); await tick(); }
    return h.render();
  };
  return h;
}

test("re-score offers only published versions, shows their identity and posts only on explicit action", async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const h = rescoreView(locale);
    h.options = [profile, nextProfile, { ...profile, id: "draft", status: "DRAFT" },
      { ...profile, id: "foreign", workspace_id: "other" }, { ...profile, id: "bad", revision: 0 }];
    const first = await h.open();
    assert.equal(h.gets[0].url, "/api/v1/workspaces/w%2Fa/evaluation/profiles");
    assert.deepEqual(first.select.options.map(o => o.value), ["", profile.id, nextProfile.id]);
    assert.equal(first.select.value, "");
    assert.match(first.html, /role="combobox"/);
    assert.match(first.html, locale === "zh-CN" ? /aria-label="重评分 · 已发布档案版本".*沿用来源运行/ :
      /aria-label="Published profile for re-scoring".*Use source run settings/);
    first.select.onChange(nextProfile.id);
    const chosen = h.render();
    assert.ok(chosen.html.includes("v8 · " + nextProfile.id));
    assert.equal(h.posts.length, 0);
    h.reply = { ...h.reply, profile_version_id: nextProfile.id };
    await Promise.all([chosen.submit.onClick(), chosen.submit.onClick()]);
    const url = "/api/v1/workspaces/w%2Fa/evaluation/experiment-runs/r%2F1/scoring-runs";
    assert.deepEqual(h.posts, [{ url, method: "POST", token: auth.accessToken,
      body: { execute: true, profile_version_id: nextProfile.id } }]);
    const receipt = h.render();
    assert.ok(receipt.text.includes(nextProfile.id));
    receipt.select.onChange("");
    await h.render().submit.onClick();
    assert.deepEqual(h.posts[1].body, { execute: true });
  }
});

test("re-score discards late profile lists and stale clicks across workspace, source and access changes", async () => {
  for (const switchScope of [
    h => { h.session.workspaceId = h.session.workspaceId === auth.workspaceId ? "another" : auth.workspaceId; },
    h => { h.runId = h.runId === "r/1" ? "r/2" : "r/1"; },
    h => { h.session.sessionId++; },
    h => { h.session.permissions = []; h.render(); h.session.permissions = ["evaluation_manage"]; },
  ]) {
    const h = rescoreView();
    let release;
    h.options = new Promise(resolve => { release = resolve; });
    const stale = await h.open();
    switchScope(h);
    h.options = [nextProfile];
    await h.open();
    assert.equal(h.gets[0].signal.aborted, true);
    release([profile]);
    await tick();
    const fresh = h.render();
    assert.deepEqual(fresh.select.options.map(o => o.value), ["", nextProfile.id]);
    assert.equal(fresh.select.value, "");
    await stale.submit.onClick();
    assert.equal(h.posts.length, 0);
    fresh.select.onChange(nextProfile.id);
    const previous = h.render().submit;
    switchScope(h);
    assert.equal((await h.open()).select.value, "");
    await previous.onClick();
    assert.equal(h.posts.length, 0);
  }
});

test("re-score blocks unavailable choices, revocation and late submission replies", async () => {
  const h = rescoreView();
  h.session.permissions = ["evaluation_read"];
  assert.equal((await h.open()).select, undefined);
  assert.equal(h.gets.length, 0);
  h.session.permissions = ["evaluation_manage"];
  const ready = await h.open();
  ready.select.onChange(profile.id);
  h.options = [{ ...profile, status: "DRAFT" }];
  h.session.accessToken = "refreshed";
  const removed = await h.open();
  assert.ok(removed.submit.disabled);
  await removed.submit.onClick();
  assert.equal(h.posts.length, 0);
  removed.select.onChange("");
  let resolve;
  h.reply = new Promise(done => { resolve = done; });
  const submitting = h.render().submit.onClick();
  h.session.permissions = [];
  assert.equal(h.render().submit, undefined);
  resolve({ id: "late", state: "PENDING", revision: 3, profile_version_id: profile.id });
  await submitting;
  h.session.permissions = ["evaluation_manage"];
  const fresh = await h.open();
  assert.ok(!fresh.text.includes(profile.id));
  assert.equal(fresh.submit.disabled, false);
  assert.equal(h.posts.length, 1);
});

test("re-score never submits a denied profile or silently retries with the source version", async () => {
  const h = rescoreView();
  h.source = { workspace_id: "other" };
  assert.equal((await h.open()).select, undefined);
  assert.equal(h.gets.length, 0);
  h.source = {};
  h.runId = "other";
  h.options = new client.ApiError("FORBIDDEN", "denied", 403);
  const denied = await h.open();
  assert.equal(denied.submit.disabled, true);
  await denied.submit.onClick();
  assert.equal(h.posts.length, 0);
  h.options = [profile];
  h.session.sessionId++;
  (await h.open()).select.onChange(profile.id);
  h.reply = new client.ApiError("FORBIDDEN", "denied", 403);
  await h.render().submit.onClick();
  const revoked = h.render();
  assert.equal(revoked.submit.disabled, true);
  assert.deepEqual(revoked.select.options.map(o => o.value), [""]);
  await revoked.submit.onClick();
  assert.equal(h.posts.length, 1);
  assert.equal(h.posts[0].body.profile_version_id, profile.id);
});

test("re-score uses the existing revision and polls until terminal failure without another POST", async () => {
  const calls = [], timers = [];
  const run = { id: "s/1", revision: 2, state: "PENDING", progress: "PENDING" };
  const responses = [
    { ...run, progress: "QUEUED" }, { ...run, progress: "RUNNING" },
    { ...run, state: "FAILED", progress: "FAILED", metrics_snapshot: { error_code: "BAD_DATA" } },
  ];
  const evaluation = api("evaluation", async (url, token, options) => {
    assert.equal(token, auth.accessToken);
    calls.push([url, options.method ?? "GET"]);
    return responses.shift();
  });
  const status = view("components/evaluation/scoring-run-status.tsx", { "@/lib/api/evaluation": evaluation },
    { window: { setTimeout: fn => timers.push(fn), clearTimeout: () => {} } });
  const props = { run, onChange: next => { props.run = next; } };
  const render = () => nodes(status.render(props));
  await render().find(n => n?.type === "button").props.onClick();
  assert.equal(evaluation.scoringPhase(props.run), "QUEUED");
  render();
  const cleanup = status.mount();
  await timers.shift()();
  assert.equal(evaluation.scoringPhase(props.run), "RUNNING");
  await timers.shift()();
  assert.ok(render().includes("BAD_DATA"));
  assert.equal(timers.length, 0);
  cleanup();
  const base = "/api/v1/workspaces/w%2Fa/evaluation/scoring-runs/s%2F1";
  assert.deepEqual(calls, [[base + "/execute", "POST"], [base + "/status", "GET"], [base + "/status", "GET"]]);
});

test("poll errors offer a read-only retry and stale results cannot update another session", async () => {
  const timers = [];
  let calls = 0;
  const evaluation = api("evaluation", async url => {
    assert.match(url, /\/status$/);
    if (!calls++) throw new Error("offline");
    return { state: "COMPLETED" };
  });
  const status = view("components/evaluation/scoring-run-status.tsx", { "@/lib/api/evaluation": evaluation },
    { window: { setTimeout: fn => timers.push(fn), clearTimeout: () => {} } });
  const props = { run: { id: "s", state: "PENDING", progress: "RUNNING" }, onChange: assert.fail };
  status.render(props);
  const cleanup = status.mount();
  await timers.shift()();
  const retry = nodes(status.render(props)).find(n => n?.type === "button");
  assert.equal(retry.props.children, "Check status again");
  cleanup();
  retry.props.onClick();
  status.render(props);
  const stop = status.mount();
  const request = timers.shift()();
  stop();
  await request;
  assert.equal(calls, 2);
});

const first = { id: "a", workspace_id: "w/a", run_id: "run", proposal_round: 0, decision_status: "PENDING", required_approvals: 2 };

test("batch votes cannot cross runs, rounds or workspaces, include stale rows or duplicates", async () => {
  const calls = [];
  const approvals = api("approvals", async (...args) => calls.push(args));
  const second = { ...first, id: "b" };
  const vote = rows => approvals.decideApprovalBatch(auth.workspaceId, rows, "deny", "token", "review");
  for (const patch of [{ run_id: "other" }, { proposal_round: 1 }, { proposal_round: null },
    { id: "a" }, { workspace_id: "other" }, { decision_status: "DENIED" }]) {
    await assert.rejects(vote([first, { ...second, ...patch }]), { code: "INVALID_APPROVAL_BATCH" });
  }
  await vote([first, second]);
  assert.deepEqual(calls, [["/api/v1/workspaces/w%2Fa/approvals/batch", "token", {
    method: "POST", body: { approval_ids: ["a", "b"], decision: "DENIED", reason: "review" },
  }]]);
});

test("the first approval vote stays visible in the conversation without resuming", async () => {
  const voted = { ...first, first_approved_at: "2026-12-21" };
  const approvals = api("approvals", async url => {
    if (url.endsWith("/agent-runs/run/approvals")) return [{ id: "a", decision_status: "PENDING" }];
    if (url.endsWith("/approvals/a")) return first;
    assert.ok(url.endsWith("/approvals/a/approve"));
    return { approval: voted, run_status: "WAITING_APPROVAL" };
  });
  const card = view("components/approvals/inline-approval-card.tsx", {
    "@/lib/api/approvals": approvals, "@/components/approvals/tool-label": { toolLabel: () => "Tool" },
  });
  const render = () => nodes(card.render({ runId: "run", onDecided: assert.fail }));
  render();
  card.mount();
  await new Promise(setImmediate);
  const before = render();
  assert.ok(before.includes(approvals.voteProgress(first, false)));
  before.find(n => n?.type === "button").props.onClick();
  await new Promise(setImmediate);
  assert.ok(render().includes("1/2 votes · Waiting for another approver"));
});

test("editing a step limit preserves frozen opt-ins and hybrid memory settings", () => {
  const helper = load("lib/agents/context-policy.ts");
  const memory = { long_term_memory: true, thread_history_search: false, scope: "USER",
    selection_policy: "hybrid_v1", active_scope_tags: ["project"], extractor_model_profile_id: "model" };
  const context_policy = { policy_version: "adaptive_context_v1", preset: "GENERAL_64K",
    soft_trigger_percent: 70, hard_trigger_percent: 85, target_percent: 55 };
  const currentRuntime = { context_policy, memory, working_state_enabled: true, allocation_profile: "rag_v1",
    tool_output_offload: { enabled: true, threshold_bytes: 2000 }, subagents: { enabled: true, templates: [] } };
  const next = helper.mergeRuntimeConfigDraft({
    currentRuntime, memoryDraft: helper.memoryDraftFromConfig(memory), contextDraft: helper.contextPolicyDraftFromPolicy(context_policy),
    runtimeDraft: { max_steps: "6", max_tool_calls: "", max_identical_calls: "", max_parallel_reads: "",
      reserved_output_tokens: "", max_retrieval_tokens: "", max_tool_result_tokens: "" },
  });
  assert.equal(next.max_steps, 6);
  for (const key of Object.keys(currentRuntime)) assert.deepEqual(next[key], currentRuntime[key]);
  assert.equal(currentRuntime.max_steps, undefined);
});

test("MA-09 and TOOL-07 progress can interleave with assistant text and a terminal event", async () => {
  const frames = [
    ["subagent.progress", { slot: 0, status: "STARTED", delegation_id: "a".repeat(32) }],
    ["tool.progress", { progress: 0.5, total: 2, message: "untrusted" }],
    ["message.delta", { delta: "hello" }], ["run.completed", {}],
  ].map(([type, payload], i) => "data: " + JSON.stringify({ type, payload, run_id: "run", sequence: i + 1 }) + "\n\n");
  const runtime = load("lib/api/agent-runtime.ts", { "@/lib/api/client": client }, {
    fetch: async () => new Response(frames.join(""), { headers: { "content-type": "text/event-stream" } }),
  });
  const events = [];
  await runtime.followAgentRun(auth, { runId: "run", signal: new AbortController().signal, onEvent: e => events.push(e) });
  assert.equal(runtime.progressLabel(events[0], false), "Subagent 1 · Started");
  assert.equal(runtime.progressLabel(events[1], false), "Tool progress · 0.5 / 2");
  assert.equal(events[2].payload.delta, "hello");
  assert.equal(events[3].type, "run.completed");
  assert.throws(() => runtime.parseAgentEventFrame('data: {"type":"unsupported"}'), { code: "STREAM_PROTOCOL_ERROR" });
});
