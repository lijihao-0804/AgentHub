const test = require("node:test");
const assert = require("node:assert/strict");
const ts = require("typescript");
const React = require("react");
const { readFileSync } = require("node:fs");
const { randomUUID } = require("node:crypto");

function mount(name, apiRequest) {
  const state = [];
  let index, effect;
  const session = { workspaceId: "w/1", accessToken: "auth", sessionId: 1, connected: true, permissions: ["evaluation_manage"] };
  const mocks = {
    react: {
      useState(initial) {
        const n = index++;
        if (!(n in state)) state[n] = initial;
        return [state[n], value => { state[n] = value; }];
      },
      useRef: value => state[index++] ??= { current: value },
      useEffect: fn => { effect ??= fn; },
      useCallback: fn => fn,
    },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale: "en-US", t: String, purposeLabel: String }) },
    "@/lib/api/client": { apiRequest },
    "@/lib/api/evaluation": { TERMINAL_RUN_STATUSES: new Set(), CANCELLABLE_RUN_STATUSES: new Set() },
  };
  const source = readFileSync(__dirname + "/app/evaluations/runs/[runId]/" + name + ".tsx", "utf8");
  const code = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022,
  }}).outputText;
  const out = {};
  new Function("exports", "require", "FormData", code)(out, key =>
    key === "react/jsx-runtime" ? require(key) : mocks[key] ?? { default: key },
    class { constructor(data) { return data; } });
  function render(blindOnly = false) {
    index = 0;
    const root = out.default({ runId: "r/2", blindOnly });
    const tree = typeof root.type === "function" ? root.type(root.props) : root;
    const nodes = [], visible = [];
    function walk(node) {
      if (Array.isArray(node)) return node.forEach(walk);
      if (typeof node === "string" || typeof node === "number") visible.push(node);
      if (!React.isValidElement(node)) return;
      nodes.push(node);
      walk(node.props.children);
    }
    walk(tree);
    return { key: root.key, nodes, text: visible.join(" "),
      submit: data => nodes.find(n => n.type === "form").props.onSubmit({ preventDefault() {}, currentTarget: data }) };
  }
  return { render, state, session, start: () => effect() };
}

test("DEV managers only, isolated view and session reset key", () => {
  const page = mount("run-detail-client");
  page.render();
  const run = { split: "HOLDOUT", id: "r" };
  page.state[3] = run; // first run state after open flag and two refs
  assert.doesNotMatch(page.render().text, /Open blind review/);
  run.split = "DEV";
  page.session.permissions = [];
  assert.doesNotMatch(page.render().text, /Open blind review/);
  page.session.permissions = ["evaluation_manage"];
  const view = page.render();
  view.nodes.find(n => n.props.children === "Open blind review").props.onClick();
  const isolated = page.render();
  assert.deepEqual(isolated.nodes.map(n => n.type), ["div", "./blind-review"]);
  page.session.sessionId++;
  assert.notEqual(page.render().key, view.key);
});

test("lazy packet, anonymous ballot, exact request bodies and unknown counts", async () => {
  const calls = [];
  const result = { status: "COMPLETED", review_count: 2, summary: {
    total: 3, rejected: 1, false_pass: 0, unknown: 2, axes: { truth: 1 },
  }};
  const responses = [
    { status: "NOT_STARTED", can_start: true, review_count: 0 },
    { status: "REVIEWING", can_vote: true, review_count: 1, summary: result.summary },
    { packet_hash: "secret", items: [{ token: "opaque", prompt: "Question", evidence: "Proof", answer: "Reply" }] },
    result,
  ];
  const page = mount("blind-review", async (url, auth, opts) => {
    calls.push({ url, auth, ...opts });
    return responses.shift();
  });
  page.render();
  assert.equal(calls.length, 0);
  const close = page.start();
  await new Promise(setImmediate);
  const ids = [randomUUID(), randomUUID(), randomUUID()];
  const form = new FormData();
  for (const id of ids) form.append("person", id);
  page.render().submit(form);
  await new Promise(setImmediate);
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1].body, { reviewers: ids.slice(0, 2), adjudicator: ids[2] });
  await page.render().nodes.find(n => n.props.children === "Open my review packet").props.onClick();
  const ballot = page.render();
  assert.match(ballot.text, /Question.*Proof.*Reply/);
  assert.doesNotMatch(ballot.text, /secret|opaque|Reviewer|False passes|Reviews submitted/);
  assert.equal(ballot.nodes.filter(n => n.type === "select" && n.props.required && n.props.defaultValue === "").length, 3);
  const vote = { action: "PASS", required_explanation: "REJECT", truth: "PASS" };
  const data = new FormData();
  for (const [key, value] of Object.entries(vote)) data.set(key + "-0", value);
  ballot.submit(data);
  await new Promise(setImmediate);
  assert.deepEqual(calls[3].body, { packet_hash: "secret", votes: [{ token: "opaque", ...vote }] });
  const path = "/api/v1/workspaces/w%2F1/evaluation/runs/r%2F2/blind-review";
  assert.deepEqual(calls.map(c => [c.method ?? "GET", c.url]), [
    ["GET", path], ["POST", path], ["GET", path + "/packet"], ["POST", path + "/votes"],
  ]);
  assert.match(page.render().text, /Unknown 2/);
  close();
  assert.ok(calls.every(c => c.signal.aborted && c.auth === "auth"));
});


test("direct link never mounts run loaders or exposes the prior workspace", () => {
  const page = mount("run-detail-client");
  const direct = page.render(true);
  assert.deepEqual(direct.nodes.map(n => n.type), ["div", "./blind-review"]);
  assert.equal(page.state.length, 0);
  page.session.workspaceId = "changed";
  assert.notEqual(page.render(true).key, direct.key);
  page.session.permissions = [];
  assert.match(page.render(true).text, /permission required/);
});
