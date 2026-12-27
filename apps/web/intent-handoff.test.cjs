// Offline React 19 development build, including StrictMode's effect replay.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { createRequire } = require("node:module");
const { spawnSync } = require("node:child_process");
const ts = require("typescript");

function compile(file) {
  return ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
    fileName: file,
    compilerOptions: { esModuleInterop: true, module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
}

test("only the latest matching document draft survives, once and for at most a minute", () => {
  const source = compile("lib/evaluation-intent-handoff.ts");
  const scope = { workspaceId: "w", userId: "u", sessionId: "1" };
  const draft = { recipe: "INTERACTIVE_TURNS", datasetId: "d", versionId: "v",
    profileVersionId: "p", name: "Original", checkTurns: true };
  const browser = new EventTarget();
  let now = 0, timer;
  browser.setTimeout = cb => { timer = cb; return 1; };
  browser.clearTimeout = () => { timer = undefined; };
  function load(win) {
    const api = {};
    new Function("exports", "window", "Date", source)(api, win, { now: () => now });
    return api;
  }
  const server = load(undefined);
  server.rememberEvaluationHandoff(scope, draft);
  assert.equal(server.takeEvaluationHandoff(scope), undefined);
  const { rememberEvaluationHandoff: save, takeEvaluationHandoff: take } = load(browser);
  save(scope, { ...draft, name: "Old" });
  const input = { ...draft, purpose: "RELEASE_GATE" };
  const identity = { ...scope };
  save(identity, input);
  input.name = identity.userId = "mutated";
  assert.equal(load(browser).takeEvaluationHandoff(scope), undefined);
  assert.deepEqual(take(scope), draft);
  assert.equal(take(scope), undefined);
  assert.equal(timer, undefined);
  for (const field of Object.keys(scope)) {
    save(scope, draft);
    assert.equal(take({ ...scope, [field]: "other" }), undefined);
    assert.equal(take(scope), undefined);
  }
  save(scope, draft);
  now += 60_000;
  assert.equal(take(scope), undefined);
  save(scope, draft);
  timer();
  assert.equal(take(scope), undefined);
  save(scope, draft);
  browser.dispatchEvent(new Event("pagehide"));
  assert.equal(take(scope), undefined);
});

function bundle() {
  const modules = {};
  const dom = createRequire(require.resolve("react-dom/client"));
  for (const [name, file] of Object.entries({
    react: "react", "react/jsx-runtime": "react-jsx-runtime", "react-dom": "react-dom",
    "react-dom/client": "react-dom-client", scheduler: "scheduler",
  })) {
    const dir = path.dirname(dom.resolve(name));
    modules[name] = fs.readFileSync(path.join(dir, "cjs", file + ".development.js"), "utf8");
  }
  for (const file of ["lib/evaluation-intent-handoff.ts", "lib/api/evaluation.ts", "lib/api/client.ts",
    "hooks/use-workspace-data.ts", "components/ui/select.tsx", "app/evaluations/experiments/page.tsx",
    "app/evaluations/experiments/profile-preflight.tsx", "components/evaluation/intent-planner.tsx",
    "components/evaluation/profile-builder.tsx"]) {
    modules["@/" + file.replace(/\.tsx?$/, "")] = compile(file);
  }
  return "const factories = {" + Object.entries(modules).map(([name, code]) =>
    JSON.stringify(name) + ":function(module,exports,require){\n" + code + "\n}"
  ).join(",\n") + "};";
}

async function exercise(factories) {
  window.IS_REACT_ACT_ENVIRONMENT = true;
  const results = [], posts = [], checks = [], requests = [], pushes = [];
  const check = (ok, message) => {
    if (!ok) throw Error(message);
    results.push("PASS " + message);
  };
  const manage = ["evaluation_manage", "workspace_read", "agent_run"];
  const session = { workspaceId: "ws", userId: "user", sessionId: 7, accessToken: "synthetic",
    connected: true, permissions: manage };
  const scope = { workspaceId: "ws", userId: "user", sessionId: "7" };
  const draft = { recipe: "INTERACTIVE_TURNS", name: "Synthetic draft", checkTurns: true,
    datasetId: "later", versionId: "v2", profileVersionId: "p2", purpose: "HOLDOUT_VALIDATION" };
  let locale = "zh-CN";
  const noop = () => null;
  const cache = {
    "next/navigation": { useRouter: () => ({ push: to => pushes.push(to) }) },
    "next/link": "a",
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale, t: String, purposeLabel: String, formatDateTime: String }) },
    "@/components/catalog/catalog-layout": { CatalogPageHeader: ({ actions }) => actions },
    "@/components/ui/states": { Panel: ({ children }) => children, InlineError: noop, EmptyState: noop,
      LoadingState: noop, SessionRequired: noop, ErrorState: ({ code }) => code },
    "@/components/ui/technical-details": noop, "@/components/ui/status-badge": noop, "@/lib/api/models": { listModelProfiles: async () => [], listProviderCredentials: async () => [] },
  };
  function require(name) {
    if (name === "./profile-preflight") name = "@/app/evaluations/experiments/profile-preflight";
    if (name in cache) return cache[name];
    const module = { exports: {} };
    factories[name](module, module.exports, require);
    return cache[name] = module.exports;
  }
  const published = (id, name) => ({ id, status: "PUBLISHED", name, revision: 1 });
  const first = { id: "first", name: "First", workspace_id: "ws" };
  let lateDataset = { ...first, id: "later", name: "Later" };
  let pauseVersions, strictRuns = 0;
  const versions = (dataset_id, id) => [
    { ...published(id), workspace_id: "ws", dataset_id, version_number: id === "v2" ? 2 : 1, item_count: 8 },
    { ...published("draft"), workspace_id: "ws", dataset_id, status: "DRAFT" },
    { ...published("wrong"), workspace_id: "ws", dataset_id: "elsewhere" },
    { ...published("foreign"), dataset_id, workspace_id: "other" },
    { ...published("unverified"), dataset_id },
  ];
  window.fetch = async (url, init) => {
    requests.push(url);
    const reply = body => ({ ok: true, status: 200, json: async () => body });
    if (url.endsWith("/experiments?limit=50")) return reply({ items: [], total: 0 });
    if (url.endsWith("/datasets?limit=200")) return reply({ items: [first], total: 201 });
    if (url.endsWith("/datasets/later")) return lateDataset ? reply(lateDataset) :
      { ok: false, status: 404, json: async () => ({ error: { code: "NOT_FOUND", message: "missing" } }) };
    if (url.endsWith("/later/versions")) {
      if (pauseVersions) await pauseVersions;
      return reply(versions("later", "v2"));
    }
    if (url.endsWith("/first/versions")) return reply(versions("first", "v1"));
    if (url.endsWith("/execution-policies")) return reply([]);
    if (url.endsWith("/pricing-snapshots")) return reply([]);
    if (url.endsWith("/profiles")) return reply([published("p2", "Second"), published("p1", "First"),
      { ...published("revoked"), status: "REVOKED" }, { ...published("foreign"), workspace_id: "other" }]);
    const body = JSON.parse(init.body);
    if (url.endsWith("/profile-preflight")) {
      return new Promise(resolve => checks.push({ body, signal: init.signal,
        finish(compatible = true) {
          resolve(reply({ compatible, mode: body.profile_version_id ? "profile" : "native", split: body.split,
            reasons: [], categories: [], recommended: [] }));
        },
      }));
    }
    if (url.endsWith("/experiments")) { posts.push(body); return reply({ id: "created" }); }
    throw Error("Unexpected route " + url);
  };
  try {
    const { act, createElement: h, useEffect, StrictMode } = require("react");
    const { rememberEvaluationHandoff: save } = require("@/lib/evaluation-intent-handoff");
    const Page = require("@/app/evaluations/experiments/page").default;
    const main = document.querySelector("main");
    const root = require("react-dom/client").createRoot(main);
    function Screen() {
      useEffect(() => { strictRuns++; }, []);
      return h(Page);
    }
    let key = 0;
    const render = () => act(async () => root.render(h(StrictMode, null, h(Screen, { key }))));
    const enter = async value => {
      if (value) save(scope, value);
      key++;
      await render();
    };
    const q = selector => main.querySelector(selector);
    const text = () => main.textContent;
    const submit = () => q("[type=submit]");
    const click = el => act(async () => el.click());
    const control = label => [...main.querySelectorAll("form label")]
      .find(el => el.textContent.startsWith(label))?.querySelector("[role=combobox]");
    const choose = async (label, prefix) => {
      await click(control(label));
      await click([...main.querySelectorAll("[role=option]")].find(o => o.textContent.startsWith(prefix)));
    };
    const forceSubmit = () => act(async () => q("form").dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true })));
    const dataset = "evaluation.experiments.datasetSelector.dataset";
    const version = "evaluation.experiments.datasetSelector.version";
    const purpose = "evaluation.experiments.labels.purpose";

    await enter(draft);
    check(strictRuns === 2 && text().includes("已带入开发实验草稿") && q("input").value === draft.name,
      "Chinese draft survives StrictMode");
    check(requests.some(url => url.endsWith("/datasets/later")) && control(dataset).textContent.includes("Later") &&
      control(version).textContent.includes("v2") && control("评分配置").textContent.includes("Second") &&
      control(purpose).disabled && control(purpose).textContent.includes("DEVELOPMENT") && !q("input[type=number]"),
      "exact later-page dataset, version, profile and locked development");
    check(checks.length === 1 && checks[0].body.profile_version_id === "p2" &&
      checks[0].body.dataset_version_id === "v2" && checks[0].body.interactive_version === "interactive-v2.2" &&
      checks[0].body.split === "DEV" && submit().disabled, "only the selected combination is checked");
    await forceSubmit();
    await choose("评分配置", "First");
    await act(async () => checks[0].finish());
    check(checks[0].signal.aborted && submit().disabled && posts.length === 0, "stale success cannot unlock submission");
    await act(async () => checks[1].finish(false));
    check(submit().disabled && text().includes("评分方式与任务不匹配"), "incompatible check blocks creation");
    await choose("交互任务评分版本", "默认评分");
    await act(async () => checks[2].finish());
    await act(async () => {
      const el = q("input");
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, "Edited");
      el.dispatchEvent(new Event("input", { bubbles: true }));
    });
    check(!submit().disabled && posts.length === 0 && pushes.length === 0, "no automatic creation or navigation");
    await click(submit());
    check(posts.length === 1 && posts[0].purpose === "DEVELOPMENT" && posts[0].split === "DEV" &&
      posts[0].name === "Edited" && posts[0].profile_version_id === "p1" && !posts[0].interactive_version &&
      posts[0].budget_policy === null && pushes.join() === "/evaluations/experiments/created",
      "explicit create uses edited values");
    await enter();
    check(!q("form"), "remount does not replay a draft");

    locale = "en-US";
    const before = checks.length;
    lateDataset = { ...lateDataset, workspace_id: "other" };
    await enter(draft);
    check(text().includes("Development draft loaded") && text().includes("Choose a dataset and version again") &&
      submit().disabled && !text().includes("Later"), "foreign lookup requires explicit reselection");
    lateDataset = null;
    await enter(draft);
    check(!control(dataset).disabled && text().includes("Choose a dataset and version again") &&
      submit().disabled, "deleted later-page dataset leaves manual selection available");
    lateDataset = { ...first, id: "later", name: "Later" };
    for (const versionId of ["draft", "foreign", "wrong", "unverified", "missing"]) {
      await enter({ ...draft, versionId });
      check(text().includes("previous version is unavailable") && submit().disabled, "blocked version " + versionId);
    }
    await enter({ ...draft, profileVersionId: "revoked" });
    await forceSubmit();
    check(checks.length === before && posts.length === 1 && control("Scoring profile").textContent.includes("Choose again"),
      "unavailable selections never silently use native scoring");
    await choose("Scoring profile", "Native scoring");
    check(checks.at(-1).body.profile_version_id === null, "explicit native choice rechecks");
    await click(q("form button.button-ghost"));
    await click(q("button"));
    check(!q("input").value && !control(purpose).disabled && !text().includes("Development draft loaded"),
      "cancel then manual create starts clean");

    let resume;
    pauseVersions = new Promise(resolve => { resume = resolve; });
    await enter(draft);
    await choose(dataset, "First");
    await choose(version, "v1");
    await act(async () => resume());
    check(control(dataset).textContent.includes("First") && control(version).textContent.includes("v1") &&
      checks.at(-1).body.dataset_version_id === "v1",
      "old versions cannot overwrite a manual selection");
    session.permissions = ["evaluation_manage", "workspace_read"];
    await render();
    await act(async () => checks.at(-1).finish());
    check(!q("form") && !text().includes(draft.name), "permission loss retires the form and preflight");
    await enter(draft);
    session.permissions = manage;
    await render();
    check(!q("form"), "denied draft is not resurrected");
    session.permissions = [];
    await enter(draft);
    check(!q("form"), "view-only members cannot consume a plan");
    session.permissions = manage;
    await render();
    check(!q("form"), "later permission changes cannot reopen a consumed plan");
    session.permissionsFailed = true;
    await enter(draft);
    check(!q("form"), "a failed access refresh overrides previously granted permissions");
    session.permissionsFailed = false;
    await render();
    check(!q("form"), "the stale draft stays discarded after access recovers");
    session.permissions = null;
    await enter(draft);
    check(!q("form"), "wait for confirmed access");
    session.userId = "another";
    await render();
    session.userId = scope.userId;
    session.permissions = manage;
    await render();
    check(!q("form"), "identity change while permissions are loading discards the pending draft");
    session.permissions = null;
    await enter(draft);
    session.permissions = manage;
    await render();
    check(q("input").value === draft.name, "load after permission confirmation");
    session.sessionId++;
    await render();
    check(!q("form") && checks.at(-1).signal.aborted, "session switch clears the active draft");
    check(checks.every(c => c.body.split === "DEV") && posts.length === 1 &&
      !location.search && !location.hash && !localStorage.length && !sessionStorage.length,
      "no holdout, extra writes or persisted handoff");
    // Render the real planner, instrumenting only synthetic HTTP and session providers.
    const Planner = require("@/components/evaluation/intent-planner").default;
    const overview = () => act(async () => root.render(h(StrictMode, null, h(Planner))));
    const plans = [], currentId = session.sessionId;
    let response, pendingPlan;
    const original = window.fetch;
    window.fetch = async (url, init) => {
      if (!url.endsWith("/intent-plan")) return original(url, init);
      const body = JSON.parse(init.body);
      plans.push({ body, signal: init.signal });
      if (pendingPlan) await pendingPlan;
      return { ok: !response.error, status: response.error ? 409 : 200, json: async () => ({
        source: body.choice ? "choice" : body.model_profile_id ? "model" : "local",
        status: response.task === "CLARIFY" ? "CLARIFY" : "OK", options: [], ...response,
      }) };
    };
    const models = cache["@/lib/api/models"];
    const model = { model: "Test model", workspace_id: "ws", provider_credential_id: "cred",
      id: "chosen", enabled: true, capabilities: { max_context_tokens: 4096 } };
    models.listModelProfiles = async () => [model, { ...model, model: "Wrong member", workspace_id: "other" },
      { ...model, model: "Off", enabled: false }];
    models.listProviderCredentials = async () => [{ enabled: true, workspace_id: "ws", id: "cred", name: "Demo" }];
    session.permissions = ["evaluation_manage"];
    await overview();
    check(!q("input"), "planner hidden without run permission");
    session.permissions = manage;
    locale = "zh-CN";
    await overview();
    const setGoal = value => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(q("input"), value);
      q("input").dispatchEvent(new Event("input", { bubbles: true }));
    });
    const pick = async (el, prefix) => {
      await click(el);
      await click([...main.querySelectorAll("[role=option]")].find(o => o.textContent.startsWith(prefix)));
    };
    const proposal = {
      task: "INTERACTIVE_TURNS", recipe: { key: "INTERACTIVE_TURNS", channel: "native", evidence: ["turns"] },
      matches: { profiles: [{ id: "p2", name: "Second", version: 1 }],
        datasets: [{ id: "v2", dataset_id: "later", name: "Later", version: 2 }] }
    };
    response = { ...proposal, matches: { ...proposal.matches, datasets_more: true } };
    await click(q(".intent-examples button"));
    check(plans.length === 1 && !plans[0].body.model_profile_id && q("footer button").disabled,
      "a partial list is not auto-selected and examples avoid paid requests");
    await pick(q(".intent-pair [role=combobox]"), "Later");
    check(!q("footer button").disabled, "manual version choice unlocks draft");
    await click(q(".intent-controls button"));
    await click(q(".intent-controls [role=combobox]"));
    check(!text().includes("Wrong member") && !text().includes("Off"), "only enabled in-scope profiles");
    await click([...main.querySelectorAll("[role=option]")].find(el => el.textContent.startsWith("Test model")));
    await setGoal("");
    await click(q(".intent-examples button"));
    check(plans.length === 1 && text().includes("可能计费") && submit().textContent.includes("同意"),
      "model examples only fill an editable draft before explicit consent");
    response = { task: "CLARIFY", options: ["INTERACTIVE_TURNS", "FACT_QA"] };
    await act(async () => {
      for (let i = 0; i < 2; i++) q("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    check(plans.length === 2 && plans[1].body.model_consent === true &&
      plans[1].body.model_profile_id === "chosen", "only one explicit model call");
    check(!q("input").value && q(".intent-context bdi").textContent === plans[1].body.goal &&
      !submit().textContent.includes("同意") && submit().disabled, "show the attached goal without resending");
    await click(q(".intent-adjust .intent-switch"));
    await setGoal("只看追问");
    check(plans.length === 2 && text().includes("可能计费"), "editing keeps the price notice and never sends");
    await forceSubmit();
    check(plans.length === 3 && plans[2].body.goal === plans[1].body.goal + " — 只看追问" &&
      plans[2].body.model_profile_id === "chosen" && plans[2].body.model_consent &&
      q(".intent-context bdi").textContent === "只看追问", "continuation uses one previous line and the same model");
    response = proposal;
    await click(q(".intent-result .intent-examples button"));
    check(JSON.stringify(plans[3].body) === '{"choice":"INTERACTIVE_TURNS"}' && !q("footer button").disabled,
      "clarification uses a catalog key and both unique values are ready");
    await click(q("footer button"));
    check(pushes.at(-1) === "/evaluations/experiments" && posts.length === 1, "no experiment auto-created");
    await enter();
    check(q("input").value.includes("Later") && checks.at(-1).body.dataset_version_id === "v2" &&
      checks.at(-1).body.split === "DEV", "real overview handoff is independently checked");
    await overview();
    await click(q(".intent-controls button"));
    await pick(q(".intent-controls [role=combobox]"), "Test model");
    await setGoal("ordinary question");
    response = { task: "CLARIFY", status: "EMPTY_RESPONSE", options: [],
      meter: { input_tokens: 120, output_tokens: 2, amount: "0.003", currency: "CNY" } };
    await forceSubmit();
    check(text().includes("没有返回有效文字") && text().includes("0.003 CNY") &&
      !submit().textContent.includes("用模型"), "meter survives empty response and the next click is local");
    await pick(q(".intent-controls [role=combobox]"), "Test model");
    response = { error: { code: "UNKNOWN_OUTCOME", message: "private transport detail" } };
    const countBefore = plans.length;
    await forceSubmit();
    check(plans.length === countBefore + 1 && !submit().textContent.includes("用模型") &&
      !text().includes("private transport detail") && text().includes("先核账"), "unknown attempts are not replayed");
    response = proposal;
    let finish;
    pendingPlan = new Promise(resolve => { finish = resolve; });
    await setGoal("text from the previous workspace");
    await forceSubmit();
    session.sessionId = currentId + 1;
    await overview();
    await act(async () => finish());
    check(plans.at(-1).signal.aborted && !q("input").value && !q(".intent-result"),
      "another session cannot inherit a late plan or its goal");
    check(!localStorage.length && !sessionStorage.length, "no goal or results persisted");
    await act(async () => root.unmount());
    results.push("DONE");
  } catch (error) {
    results.push("FAIL " + error.stack, requests.join(" "), document.querySelector("main").textContent);
  }
  document.querySelector("pre").textContent = results.join("\n");
}

test("real React experiment handoff with synthetic HTTP", () => {
  const chrome = [process.env.CHROME_BIN, "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", "/usr/bin/chromium", "/usr/bin/google-chrome"]
    .find(file => file && fs.existsSync(file));
  assert.ok(chrome, "Set CHROME_BIN to Chromium");
  const temp = path.resolve(os.tmpdir());
  const dir = fs.mkdtempSync(path.join(temp, "agenthub-intent-"));
  try {
    const file = path.join(dir, "offline.html");
    const js = "const process={env:{NODE_ENV:'development'}};" + bundle() + "\n(" + exercise + ")(factories);";
    fs.writeFileSync(file, '<!doctype html><meta charset=utf-8><meta http-equiv="Content-Security-Policy" ' +
      'content="default-src \'none\'; script-src \'unsafe-inline\'"><main></main><pre>FAIL unfinished</pre><script>' +
      js.replace(/<\/script/gi, "<\\/script") + "</script>");
    const result = spawnSync(chrome, [
      "--headless=new", "--disable-background-networking", "--disable-sync", "--disable-extensions",
      "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--disable-component-update",
      "--host-resolver-rules=MAP * ~NOTFOUND", "--user-data-dir=" + path.join(dir, "profile"),
      "--virtual-time-budget=18000", "--dump-dom", pathToFileURL(file).href,
    ], { encoding: "utf8", timeout: 45000, windowsHide: true, maxBuffer: 8 * 1024 * 1024 });
    assert.equal(result.status, 0, result.error?.message || result.stderr.slice(-700));
    const report = result.stdout.match(/<pre>([\s\S]*?)<\/pre>/)?.[1];
    assert.ok(report?.endsWith("DONE") && !report.includes("FAIL"), report || result.stderr.slice(-500));
    console.log(report);
  } finally {
    if (path.dirname(dir) === temp && path.basename(dir).startsWith("agenthub-intent-")) {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
    }
  }
});
