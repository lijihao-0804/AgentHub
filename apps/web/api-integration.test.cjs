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
