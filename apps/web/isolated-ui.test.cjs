// node --test apps/web/isolated-ui.test.cjs
// Real React DOM, an ephemeral browser profile and an offline fetch fixture.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { createRequire } = require("node:module");
const { spawnSync } = require("node:child_process");
const ts = require("typescript");

const chrome = [
  process.env.CHROME_BIN,
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "/usr/bin/chromium", "/usr/bin/google-chrome",
].find(file => file && fs.existsSync(file));

function bundle() {
  const modules = {};
  const domRequire = createRequire(require.resolve("react-dom/client"));
  for (const [name, file] of Object.entries({
    react: "react", "react/jsx-runtime": "react-jsx-runtime", "react-dom": "react-dom",
    "react-dom/client": "react-dom-client", scheduler: "scheduler",
  })) {
    const base = path.dirname(domRequire.resolve(name));
    modules[name] = fs.readFileSync(path.join(base, "cjs", file + ".production.js"), "utf8");
  }
  for (const file of [
    "lib/api/client.ts", "lib/api/approvals.ts", "lib/api/evaluation.ts", "lib/api/agent-runtime.ts",
    "hooks/use-approval-votes.ts", "hooks/use-workspace-data.ts", "components/evaluation/scoring-run-status.tsx", "components/approvals/inline-approval-card.tsx",
    "components/apps/app-conversation-pane.tsx", "components/apps/turn-submission.ts",
    "app/approvals/page.tsx",
  ]) {
    modules["@/" + file.replace(/\.tsx?$/, "")] = ts.transpileModule(
      fs.readFileSync(path.join(__dirname, file), "utf8"), {
        fileName: file,
        compilerOptions: { esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
      }).outputText;
  }
  return "const factories = {" + Object.entries(modules).map(([name, code]) =>
    JSON.stringify(name) + ": function(module,exports,require){\n" + code + "\n}"
  ).join(",\n") + "};";
}

async function scenarios(factories) {
  const results = [];
  window.addEventListener("error", event => results.push("FAIL " + event.message));
  window.addEventListener("unhandledrejection", event => results.push("FAIL " + event.reason));
  const check = (value, label) => results.push((value ? "PASS " : "FAIL ") + label);
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const session = { workspaceId: "sandbox", accessToken: "fake", connected: true, sessionId: 1,
    userId: "actor", permissions: ["evaluation_manage", "approve_action", "agent_run"], takeTaskDraft: () => "hello" };
  const id = x => x;
  const noop = () => null;
  const i18n = { t: id, locale: "en-US", formatCount: String, formatDateTime: String,
    formatDurationMs: String, errorText: id, statusLabel: id };
  const mocks = {
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => i18n },
    "@/components/ui/status-badge": ({status}) => status,
    "@/components/ui/states": { InlineError: ({error}) => error?.code ?? null, Panel: ({children}) => children,
      EmptyState: noop, LoadingState: noop, ErrorState: noop },
    "@/components/catalog/catalog-layout": { CatalogPageHeader: noop, CatalogToolbar: noop },
    "@/components/approvals/tool-label": { toolLabel: id },
    "@/components/ui/markdown": { Markdown: ({text}) => text },
    "@/components/ui/use-auto-scroll": { useAutoScroll: () => ({ following: true }) },
    "@/lib/research/profiles": { readResearchProfilePreference: () => null },
  };
  function require(key) {
    if (key in mocks) return mocks[key];
    if (!factories[key]) return noop;
    const module = { exports: {} };
    factories[key](module, module.exports, require);
    return mocks[key] = module.exports;
  }
  const React = require("react");
  const root = require("react-dom/client").createRoot(document.querySelector("main"));
  const render = async (name, props) => {
    require("react-dom").flushSync(() => {
      root.render(React.createElement(typeof name === "string" ? require("@/" + name).default : name, props));
    });
    await wait(100);
  };
  const text = () => document.querySelector("main").textContent;
  const buttons = () => [...document.querySelectorAll("button")];
  const button = label => buttons().find(b => b.textContent === label);
  const click = async b => {
    if (!b) throw Error("Missing button: " + text());
    require("react-dom").flushSync(() => b.click());
    await wait(100);
  };
  const row = { id: "one", workspace_id: "sandbox", run_id: "run", tool_identity: "create_ticket",
    required_approvals: 2, decision_status: "PENDING", execution_status: "NOT_STARTED", requested_by: "requester",
    proposal_round: 1, logical_action_id: "action" };
  let rows = [row], writes = 0, reads = 0, stream;
  const turnRequests = [];
  let cancelRequests = 0;
  let finishExecute, finishRead, readSignal, blockedReads = 0;
  const phases = ["RUNNING", "FAILED"];
  const score = progress => ({ id: "score", state: progress === "FAILED" ? "FAILED" : "PENDING", progress,
    metrics_snapshot: progress === "FAILED" ? { error_code: "BAD_DATA" } : {} });
  window.fetch = async (url, options) => {
    if (!url.startsWith("/api/v1/workspaces/sandbox/")) throw Error("unexpected URL");
    if (url.endsWith("/slow/execute")) {
      return new Promise(resolve => { finishExecute = () => resolve(Response.json(score("QUEUED"))); });
    }
    if (url.endsWith("/slow/status")) {
      blockedReads++;
      readSignal = options.signal;
      return new Promise(resolve => { finishRead = () => resolve(Response.json(score("FAILED"))); });
    }
    if (url.endsWith("/execute")) { writes++; return Response.json(score("QUEUED"), {status:202}); }
    if (url.endsWith("/status")) {
      reads++;
      if (reads === 1) return Response.json({error:{code:"TEMP",message:"offline"}}, {status:503});
      return Response.json(score(phases.shift()));
    }
    if (url.endsWith("/turns/stream")) {
      turnRequests.push(JSON.parse(options.body));
      if (turnRequests.length === 2) throw Error("uncertain");
      return new Response(new ReadableStream({ start(c) {
        stream = c;
        options.signal.addEventListener("abort", () => c.error(options.signal.reason), { once: true });
      } }), {
        headers: { "Content-Type": "text/event-stream", "X-AgentHub-Run-Id": "run" },
      });
    }
    if (url.endsWith("/agent-runs/run/cancel")) {
      cancelRequests++;
      return Response.json({ status: "CANCEL_REQUESTED" });
    }
    if (url.endsWith("/agent-runs/run/approvals")) return Response.json(rows.map(({id,decision_status}) => ({id,decision_status})));
    if (url.includes("/approvals?")) return Response.json({items:rows,total:rows.length});
    if (url.endsWith("/approvals/one")) return Response.json(rows[0]);
    if (url.endsWith("/approvals/batch")) {
      const body = JSON.parse(options.body);
      check(body.decision === "APPROVED" && body.approval_ids.join() === "one,two", "only selected approvals submitted");
      rows = [{...row, first_approved_at:"2026-01-02"}, {...rows[1], decision_status:"APPROVED"}];
      return Response.json({items:rows,run_status:"WAITING_APPROVAL"});
    }
    if (url.endsWith("/one/approve")) {
      writes++;
      rows = [{ ...row, first_approved_at: "2026-01-01" }];
      return Response.json({approval:rows[0], run_status:"WAITING_APPROVAL"});
    }
    throw Error("unexpected route " + url);
  };
  try {
    const Status = require("@/components/evaluation/scoring-run-status").default;
    function Score() {
      const [run, set] = React.useState(score("PENDING"));
      return React.createElement(Status, {run, onChange:set});
    }
    await render(Score);
    await click(button("Execute re-score"));
    check(text().includes("QUEUED"), "202 is queued");
    await wait(2600);
    check(text().includes("TEMP"), "poll error is visible");
    await click(button("Check status again"));
    check(text().includes("RUNNING"), "read-only retry reaches running");
    await wait(5200);
    check(text().includes("BAD_DATA") && reads === 3 && writes === 1, "terminal failure stops polling");

    let stale = 0;
    const slow = progress => ({run:{...score(progress), id:"slow"},onChange:() => { stale++; }});
    await render(Status, slow("PENDING"));
    await click(button("Execute re-score"));
    await render(noop);
    finishExecute();
    await wait(100);
    check(stale === 0, "late execute response ignored after leaving the page");
    stale = 0;
    await render(Status, slow("QUEUED"));
    await wait(5200);
    check(blockedReads === 1, "slow status checks never overlap");
    await render(noop);
    finishRead();
    await wait(100);
    check(readSignal.aborted && stale === 0, "in-flight poll cancelled on unmount");

    const card = "components/approvals/inline-approval-card";
    const props = {runId:"run",onDecided:() => { throw Error("premature resume"); }};
    await render(card, props);
    await click(button("Approve"));
    await render(card, {...props, refreshKey:2});
    check(text().includes("1/2") && button("Approve")?.disabled, "first voter cannot cast another vote after refresh");
    session.userId = "other"; session.sessionId++;
    await render(card, {...props, refreshKey:3});
    check(button("Approve") && !button("Approve").disabled, "another user can supply the second vote");
    rows = [{...row, requested_by:"other"}, {...row,id:"two"}];
    await render("app/approvals/page");
    check(button("approvals.card.approve")?.disabled, "requester cannot approve own quorum action");
    for (const box of document.querySelectorAll('input[type="checkbox"]')) await click(box);
    check(button("Approve selected")?.disabled, "batch cannot bypass voter eligibility");

    await render(noop);
    rows = [row, {...row,id:"two"}];
    await render("app/approvals/page");
    for (const box of document.querySelectorAll('input[type="checkbox"]')) await click(box);
    await click(button("Approve selected"));
    check(text().includes("1/2") && button("approvals.card.approve")?.disabled, "mixed batch keeps first vote pending");

    await render("components/apps/app-conversation-pane", {threadId:"thread", turns:{data:[],loaded:true,reload:noop}, onTurnCompleted:noop});
    await click(document.querySelector('button[type="submit"]'));
    let sequence = 0;
    async function emit(type, payload) {
      const event = {type,payload,sequence:++sequence,run_id:"run"};
      stream.enqueue(new TextEncoder().encode("data: " + JSON.stringify(event) + "\n\n"));
      await wait(100);
    }
    const child = (slot, status) => emit("subagent.progress", {slot,status,delegation_id:String(slot).repeat(32)});
    await child(0,"STARTED");
    await child(1,"STARTED");
    await child(1,"SUCCEEDED");
    check(text().includes("Subagent 1") && !text().includes("Subagent 2 · Started"), "a sibling still running stays visible");
    await emit("tool.progress",{tool_call_id:"t",progress:2,total:3,message:"PRIVATE"});
    check(text().includes("2 / 3") && !text().includes("PRIVATE"), "tool progress is numeric");
    await emit("tool.completed",{tool_call_id:"t"});
    check(text().includes("Subagent 1"), "tool completion retains active child");
    await child(0,"SUCCEEDED");
    await emit("message.delta",{delta:"Done"});
    check(text().includes("Done") && !text().includes("Started"), "text follows child completion");
    stream.close();
    await render(noop);
    await render("components/apps/app-conversation-pane", {
      threadId:"recovery", turns:{data:[],loaded:true,reload:noop}, onTurnCompleted:noop,
    });
    const composer = document.querySelector("textarea");
    await click(document.querySelector('button[type="submit"]'));
    const edit = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
    edit.call(composer, "new draft");
    composer.dispatchEvent(new Event("input", { bubbles:true }));
    await wait(100);
    await click(button("appThread.conversation.recoverUncertain"));
    check(turnRequests.length === 3 && turnRequests[1].client_token === turnRequests[2].client_token &&
      turnRequests[2].input_text === "hello", "recovery uses the original request");
    await emit("message.delta", {delta:"incomplete answer"});
    check(text().includes("incomplete answer"), "partial recovery is visible while active");
    await click(button("appThread.conversation.stop"));
    check(cancelRequests === 1 && !button("appThread.conversation.stop") &&
      !button("appThread.conversation.recoverUncertain") && !text().includes("incomplete answer") &&
      text().includes("appThread.conversation.cancelRequested") && !text().includes("REQUEST_FAILED") &&
      composer.value === "new draft" && !composer.disabled, "Stop clears partial recovery and retains the edited draft");
    root.unmount();
    results.push("DONE");
  } catch (error) { results.push("FAIL " + error.stack + " " + text().slice(0,300)); }
  document.querySelector("pre").textContent = results.join("\n");
}

test("isolated browser UI", () => {
  assert.ok(chrome, "Set CHROME_BIN to a local Chromium executable");
  const dir = fs.mkdtempSync(path.join(__dirname, ".ui-test-"));
  try {
    const file = path.join(dir, "test.html");
    const script = "const process = {env:{NODE_ENV:'production'}};" + bundle() + "\n(" + scenarios + ")(factories);";
    fs.writeFileSync(file, '<!doctype html><meta charset=utf-8><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'"><main></main><pre>FAIL unfinished</pre><script>' +
      script.replace(/<\/script/gi, "<\\/script") + "</script>");
    const result = spawnSync(chrome, [
      "--headless=new", "--disable-background-networking", "--disable-sync", "--disable-extensions",
      "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--disable-component-update",
      "--user-data-dir=" + path.join(dir, "profile"), "--virtual-time-budget=26000", "--dump-dom", pathToFileURL(file).href,
    ], {encoding:"utf8", timeout:45000, windowsHide:true, maxBuffer: 8*1024*1024});
    assert.equal(result.status, 0, result.error?.message || result.stderr.slice(-700));
    const report = result.stdout.match(/<pre>([\s\S]*?)<\/pre>/)?.[1];
    assert.ok(report?.endsWith("DONE") && !report.includes("FAIL"), report || result.stderr.slice(-500));
    console.log(report);
  } finally {
    if (path.dirname(dir) === __dirname && path.basename(dir).startsWith(".ui-test-")) {
      fs.rmSync(dir, {recursive:true, force:true, maxRetries:5});
    }
  }
});
