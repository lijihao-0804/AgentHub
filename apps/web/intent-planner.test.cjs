// No browser, credentials, network or persisted state. Exercise the planner handlers
// with synthetic HTTP, including a token refresher that would normally replay 401s.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");

function harness(locale = "zh-CN") {
  const win = new EventTarget();
  const session = { workspaceId: "w", userId: "u", sessionId: 2, connected: true, accessToken: "fixture",
    permissions: ["agent_run", "evaluation_manage", "workspace_read"] };
  const calls = [], slots = [];
  let cursor, cleanup, key, tree;
  const state = {
    session, calls, win, models: ["a", "b"], reads: [], routes: [], drafts: [],
    reply: () => Response.json({ source: "model", task: "CLARIFY", options: [], status: "CLARIFY" }),
  };
  const imports = {
    react: {
      useState(initial) {
        const i = cursor++;
        if (!(i in slots)) slots[i] = initial;
        return [slots[i], value => { slots[i] = value; }];
      },
      useRef(value) { return slots[cursor++] ??= { current: value }; },
      useEffect(fn) { cleanup ??= fn(); },
    },
    "next/link": "a", "next/navigation": { useRouter: () => ({ push: url => state.routes.push(url) }) },
    "@/components/ui/select": "select",
    "@/components/evaluation/profile-builder": { recipeKeys: ["FACT_QA"], recipeTitle: key => key },
    "@/lib/evaluation-intent-handoff": {
      rememberEvaluationHandoff: (scope, value) => state.drafts.push({ scope, value }),
    },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale }) },
  };
  function load(file) {
    const exports = {};
    const source = ts.transpileModule(fs.readFileSync(path.join(__dirname, file), "utf8"), {
      fileName: file, compilerOptions: { esModuleInterop: true, target: ts.ScriptTarget.ES2022,
        module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    new Function("exports", "require", "window", "fetch", source)(exports,
      id => imports[id] ?? require(id), win, async (url, init) => {
        if (url.endsWith("/model-profiles") || url.endsWith("/provider-credentials")) {
          state.reads.push({ url, method: init.method, signal: init.signal });
          if (state.pause) await state.pause;
          if (url.endsWith("/provider-credentials")) {
            return Response.json([{ workspace_id: "w", enabled: true, id: "c", name: "Demo" }]);
          }
          return Response.json([...state.models, "disabled", "foreign"].map(id => ({
            workspace_id: id === "foreign" ? "other" : "w", enabled: id !== "disabled", id,
            model: id, provider_credential_id: "c", capabilities: { max_context_tokens: 1000 },
          })));
        }
        calls.push({ url, body: init.body && JSON.parse(init.body), signal: init.signal, redirect: init.redirect });
        return state.reply();
      });
    return exports;
  }
  const client = imports["@/lib/api/client"] = load("lib/api/client.ts");
  state.client = client;
  state.api = imports["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  imports["@/lib/api/tenancy"] = load("lib/api/tenancy.ts");
  imports["@/lib/api/models"] = load("lib/api/models.ts");
  state.refreshes = 0;
  client.setTokenRefresher(async () => { state.refreshes++; return "renewed"; });
  const Planner = load("components/evaluation/intent-planner.tsx").default;
  function render() {
    const wrapper = Planner();
    if (key !== wrapper?.key) {
      cleanup?.(); cleanup = null; slots.length = 0; key = wrapper?.key;
    }
    cursor = 0;
    tree = wrapper && wrapper.type(wrapper.props);
    return tree;
  }
  function nodes(el) {
    if (Array.isArray(el)) return el.flatMap(nodes);
    return el?.props ? [el, ...nodes(el.props.children)] : [];
  }
  const get = type => nodes(render()).find(el => el.type === type)?.props;
  const click = label => nodes(render()).find(el => el.type === "button" && el.props.children === label).props.onClick();
  const type = value => get("input").onChange({ target: { value } });
  const send = () => get("form").onSubmit({ preventDefault() {} });
  const controls = () => nodes(render()).find(el => el.props.className === "intent-controls").props.children[0].props;
  const result = () => nodes(render()).find(el => el.props.revise);
  const recommendation = () => result()?.props;
  function actions() {
    const el = result();
    if (!el) return [];
    // Evaluate the real nested recommendation with separate hook slots.
    cursor = slots.length;
    const items = nodes(el.type(el.props));
    return items.filter(n => n.type === "a" || n.type === "button").map(n => n.props);
  }
  async function select() {
    await controls().onClick();
    get("select").onChange("a");
  }
  const tick = () => new Promise(resolve => setImmediate(resolve));
  return Object.assign(state, { get, click, type, send, select, tick, render, controls, recommendation, actions,
    clear: () => nodes(render()).find(el => el.props.className === "intent-clear").props.onClick(),
    submit: () => nodes(render()).find(el => el.props.type === "submit").props });
}

test("a definite local match opens the only model in one click, including cached re-entry", async () => {
  const h = harness();
  h.models = ["a"];
  h.reply = () => Response.json({ source: "local", status: "OK", task: "RESULTS", options: [] });
  h.type("看上次的结果"); h.send(); await h.tick();
  const button = h.controls();
  assert.equal(button.children, "交给模型规划");
  await Promise.all([button.onClick(), button.onClick()]);
  assert.equal(h.get("input").value, "看上次的结果");
  assert.equal(h.get("select").value, "a");
  assert.equal(h.submit().children[0], "同意并用模型规划");
  assert.equal(h.recommendation(), undefined);
  h.click("切回本地");
  h.send(); await h.tick();
  await h.click("交给模型规划");
  assert.equal(h.get("input").value, "看上次的结果");
  assert.equal(h.get("select").value, "a");
  assert.equal(h.reads.length, 2);
  assert.deepEqual(h.calls.map(c => c.body), [{ goal: "看上次的结果" }, { goal: "看上次的结果" }]);
  assert.deepEqual(h.routes, []);
});

test("a local follow-up keeps two removable lines, never a hidden or recursive model prompt", async () => {
  const h = harness();
  h.models = ["a"];
  h.reply = () => Response.json({ source: "local", status: "CLARIFY", task: "CLARIFY", options: [] });
  for (const goal of ["淘汰", "上一句", "当前句"]) { h.type(goal); h.send(); await h.tick(); }
  assert.equal(h.calls.at(-1).body.goal, "上一句 — 当前句");
  await h.click("交给模型规划");
  assert.equal(h.get("bdi").children, "上一句");
  assert.equal(h.get("input").value, "当前句");
  h.clear();
  assert.equal(h.submit().disabled, true);
  assert.equal(h.get("bdi").children, "上一句");
  h.type("改写"); h.click("移除");
  assert.equal(h.get("input").value, "改写");
  assert.equal(h.get("bdi"), undefined);
  h.reply = () => Response.json({ source: "model", status: "OK", task: "VOICE", options: [] });
  h.send(); h.send(); await h.tick();
  assert.equal(h.calls.length, 4);
  assert.deepEqual(h.calls[3].body, { goal: "改写", model_consent: true, model_profile_id: "a" });
  assert.deepEqual(h.routes, []);
  assert.deepEqual(h.actions().filter(a => a.href).map(a => a.href), ["/evaluations/voice"]);
});

test("model routes are fixed, a complete DEV draft opens once and changing scope retires both", async () => {
  const h = harness();
  await h.select();
  const recipe = { key: "FACT_QA", channel: "native", evidence: [] };
  const matches = { datasets: [{ id: "v", dataset_id: "d", name: "Demo", version: 1 }],
    profiles: [{ id: "p", name: "Score", version: 2 }], datasets_more: false, profiles_more: false };
  h.reply = () => Response.json({ source: "model", status: "OK", task: recipe.key, options: [],
    recipe, matches, url: "/evaluations/release-gates", purpose: "HOLDOUT_VALIDATION" });
  h.type("只核对答案"); h.send(); await h.tick();
  const actions = h.actions();
  assert.deepEqual(actions.filter(a => a.href).map(a => a.href), ["/evaluations/platform?recipe=FACT_QA"]);
  assert.equal(h.routes.length + h.drafts.length, 0);
  const open = actions.find(a => a.children === "带入开发实验 →");
  assert.equal(open.disabled, false);
  open.onClick(); open.onClick();
  assert.deepEqual(h.routes, ["/evaluations/experiments"]);
  assert.deepEqual(h.drafts, [{ scope: { workspaceId: "w", userId: "u", sessionId: "2" },
    value: { recipe: "FACT_QA", datasetId: "d", versionId: "v", profileVersionId: "p",
      name: "FACT_QA · Demo v1", checkTurns: false } }]);
  h.session.sessionId++;
  assert.deepEqual(h.actions(), []);
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.calls.length, 1);
});

test("uncertain, malformed or conflicting suggestions never select a task or leave a draft", async () => {
  const h = harness();
  for (const response of [
    { task: "CLARIFY", status: "CLARIFY", options: ["FACT_QA"] },
    { task: "CLARIFY", status: "CLARIFY", options: ["PUBLISH"] },
    { task: "RESULTS", status: "EMPTY_RESPONSE" },
    { task: "FACT_QA", recipe: { key: "APPROVAL", channel: "native", evidence: [] } },
    { task: "HOLDOUT_VALIDATION" },
  ]) {
    await h.select();
    h.reply = () => Response.json({ source: "model", status: "OK", options: [], ...response });
    h.type("未定"); h.send(); await h.tick();
    assert.equal(h.actions().some(a => a.href), false);
    assert.equal(!!h.recommendation(), response.options?.[0] === "FACT_QA");
    h.click("新会话");
  }
  assert.equal(h.calls.length, 5);
  assert.equal(h.routes.length + h.drafts.length, 0);
});

async function localClarify(h, goal) {
  const reply = h.reply;
  h.reply = () => Response.json({ source: "local", task: "CLARIFY", status: "CLARIFY", options: [] });
  h.type(goal); h.send(); await h.tick();
  h.reply = reply;
  assert.deepEqual(h.calls.at(-1).body, { goal });
  assert.equal(h.get("bdi").children, goal);
  assert.equal(h.get("input").value, "");
}

test("local clarification hands the original goal to one model only after separate consent", async () => {
  const h = harness();
  h.models = ["a"];
  const goal = "回复质量怎么样？";
  await localClarify(h, goal);
  await h.click("交给模型规划");
  assert.deepEqual(h.reads.map(r => r.method), ["GET", "GET"]);
  assert.equal(h.get("select").value, "a");
  assert.equal(h.get("input").value, goal);
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.submit().children[0], "同意并用模型规划");
  let prevented = false;
  h.get("input").onKeyDown({ key: "Enter", nativeEvent: {}, preventDefault() { prevented = true; } });
  assert.ok(prevented);
  assert.equal(h.calls.length, 1);
  h.send(); h.send(); await h.tick();
  assert.deepEqual(h.calls.map(c => c.body), [{ goal }, { goal, model_profile_id: "a", model_consent: true }]);
  assert.equal(h.submit().children[0], "用模型规划");
  h.type("只看引用"); h.send(); await h.tick();
  assert.equal(h.calls[2].body.goal, goal + " — 只看引用");
});

test("a late model list cannot hand off after new chat, pagehide, account switch or a changed draft", async () => {
  for (const change of [h => h.click("新会话"), h => h.win.dispatchEvent(new Event("pagehide")),
    h => h.session.userId = "other", h => h.type("新的补充")]) {
    const h = harness();
    h.models = ["a"];
    await localClarify(h, "之前的目标");
    let finish;
    h.pause = new Promise(resolve => { finish = resolve; });
    const loading = h.click("交给模型规划");
    change(h); h.render();
    finish(); await loading;
    assert.equal(h.reads.length, 2);
    assert.ok(h.reads.every(r => r.signal.aborted));
    assert.equal(h.get("select"), undefined);
    assert.equal(h.submit().children[0], "生成计划");
    assert.notEqual(h.get("input").value, "之前的目标");
    assert.equal(h.calls.length, 1);
  }
});

test("no eligible model leaves the local clarification editable without another request", async () => {
  const h = harness();
  h.models = [];
  await localClarify(h, "仍可修改");
  await h.click("交给模型规划");
  assert.equal(h.get("select"), undefined);
  h.recommendation().revise();
  assert.equal(h.get("input").value, "仍可修改");
  assert.equal(h.calls.length, 1);
});

test("a cached single model still needs handoff and fresh consent after returning to local", async () => {
  const h = harness();
  h.models = ["a"];
  await h.select();
  h.click("切回本地");
  await localClarify(h, "只检查拒绝审批");
  h.click("交给模型规划");
  assert.equal(h.reads.length, 2);
  assert.equal(h.get("input").value, "只检查拒绝审批");
  assert.equal(h.submit().children[0], "同意并用模型规划");
  h.type("");
  h.click("切回本地");
  h.get("select").onChange("a");
  assert.equal(h.get("input").value, "");
  assert.equal(h.submit().disabled, true);
  assert.equal(h.calls.length, 1);
});

test("multiple models require selection, editing the draft replaces the original exactly once", async () => {
  const h = harness("en");
  await localClarify(h, "Review replies");
  await h.controls().onClick();
  assert.equal(h.get("select").value, "");
  assert.equal(h.get("bdi").children, "Review replies");
  h.get("select").onChange("b");
  assert.equal(h.get("input").value, "Review replies");
  assert.equal(h.calls.length, 1);
  h.type("Review replies for omissions"); h.send(); await h.tick();
  assert.deepEqual(h.calls[1].body, { goal: "Review replies for omissions", model_profile_id: "b", model_consent: true });
});

test("local edit restores a single editable copy, and removal never resurrects the goal", async () => {
  const h = harness();
  await localClarify(h, "原话");
  h.recommendation().revise();
  assert.equal(h.get("input").value, "原话");
  assert.equal(h.get("bdi"), undefined);
  await localClarify(h, "原话改写");
  h.click("移除");
  assert.equal(h.recommendation(), undefined, "removed goal also retires the previous action");
  await h.select();
  assert.equal(h.get("input").value, "");
  assert.equal(h.submit().disabled, true);
  h.send(); await h.tick();
  assert.equal(h.calls.length, 2);
});

test("removing the older local line before model selection retires its result and hands over only the edit", async () => {
  const h = harness();
  h.models = ["a"];
  await localClarify(h, "不再考虑");
  h.reply = () => Response.json({ source: "local", task: "RESULTS", options: [], status: "OK" });
  h.type("只看已有报告"); h.send(); await h.tick();
  h.click("移除上一轮");
  assert.equal(h.recommendation(), undefined);
  await h.click("交给模型规划");
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.get("input").value, "只看已有报告");
  assert.equal(h.calls.length, 2);
});

test("planEvaluation is single-attempt for all bodies, but ordinary requests still renew and replay", async () => {
  const h = harness();
  const auth = { workspaceId: "w", accessToken: "fixture" };
  const denial = status => Response.json({ error: { code: "DENIED" } }, { status });
  h.reply = () => denial(401);
  for (const body of [{ goal: "local" }, { choice: "FACT_QA" }, { goal: "paid", model_profile_id: "a", model_consent: true }]) {
    await assert.rejects(h.api.planEvaluation(auth, body), { status: 401, code: "DENIED" });
  }
  assert.equal(h.refreshes, 0);
  assert.equal(h.calls.length, 3);
  assert.ok(h.calls.every(c => c.redirect === "error" && c.url.endsWith("/evaluation/intent-plan")));
  const denied = [];
  h.win.addEventListener("agenthub:workspace-denied", e => denied.push(e.detail));
  h.reply = () => denial(403);
  await assert.rejects(h.api.planEvaluation(auth, { goal: "x" }), { status: 403 });
  assert.deepEqual(denied, ["w"]);
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(h.api.planEvaluation({ ...auth, signal: controller.signal }, { goal: "x" }), { name: "AbortError" });
  assert.equal(h.calls.length, 4);
  h.reply = () => h.calls.length === 5 ? denial(401) : Response.json({ ok: true });
  assert.deepEqual(await h.client.apiRequest("/ordinary", "fixture", { method: "POST", body: {} }), { ok: true });
  assert.equal(h.refreshes, 1);
  assert.equal(h.calls.length, 6);
  assert.ok(h.calls.slice(4).every(c => c.redirect === undefined));
});

test("single-attempt GET cannot join a default GET, while ordinary GETs still coalesce", async () => {
  const h = harness();
  const get = options => h.client.apiRequest("/same", "fixture", options);
  await Promise.all([get(), get(), get({ singleAttempt: true })]);
  assert.deepEqual(h.calls.map(c => c.redirect), [undefined, "error"]);
});

test("a mismatched successful envelope cannot authorize another model turn", async () => {
  const h = harness();
  await h.select();
  h.reply = () => Response.json({ source: "local", task: "FACT_QA", status: "OK", options: [] });
  h.type("goal"); h.send(); await h.tick();
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.submit().children[0], "生成计划");
  assert.equal(h.calls.length, 1);
});

test("local by default, first Enter targets consent, only confirmed follow-ups accept Enter", async () => {
  const h = harness();
  h.reply = () => Response.json({ source: "local", task: "FACT_QA", options: [], status: "OK" });
  h.type("核对事实"); h.send(); await h.tick();
  assert.deepEqual(h.calls[0].body, { goal: "核对事实" });
  await h.select();
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.get("input").value, "核对事实");
  assert.equal(h.calls.length, 1);
  h.type("评估客服");
  const enter = (isComposing = false) => {
    let prevented = false;
    h.get("input").onKeyDown({ key: "Enter", nativeEvent: { isComposing }, preventDefault() { prevented = true; } });
    return prevented;
  };
  assert.ok(enter());
  assert.equal(h.calls.length, 1);
  h.reply = () => Response.json({ source: "model", task: "FACT_QA", options: [], status: "OK" });
  h.send(); await h.tick();
  assert.ok(enter(true));
  assert.equal(enter(), false);
  h.click("新会话");
  assert.equal(h.submit().children[0], "生成计划");
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.calls.length, 2);
});

test("one line, 400 code points including separator, no recursive history or implicit requests", async () => {
  const h = harness("en");
  await h.select();
  assert.equal(h.calls.length, 0);
  h.type("First"); h.send(); h.send(); await h.tick();
  assert.equal(h.get("bdi").children, "First");
  assert.equal(h.submit().children[0], "Plan with model");
  h.type("🙂".repeat(393)); h.send();
  assert.equal(h.submit().disabled, true);
  assert.equal(h.calls.length, 1);
  h.type("🙂".repeat(392)); h.send(); await h.tick();
  assert.equal(Array.from(h.calls[1].body.goal).length, 400);
  assert.equal(h.get("bdi").children, "🙂".repeat(392));
  h.click("Remove"); h.type("a\u2028b\nc"); h.send(); await h.tick();
  assert.deepEqual(h.calls[2].body, { goal: "a b c", model_profile_id: "a", model_consent: true });
  h.type("d"); h.send(); await h.tick();
  assert.equal(h.calls[3].body.goal, "a b c — d");
  h.get("select").onChange("b");
  assert.equal(h.get("bdi"), undefined);
  assert.equal(h.submit().children[0], "Agree and plan with model");
  h.click("Switch to local");
  assert.equal(h.submit().children[0], "Plan");
  h.type("㍿".repeat(101)); h.send();
  assert.equal(h.calls.length, 4);
});

test("failure after successful consent drops model and context, no renewal replay or local retry", async () => {
  for (const status of [401, 403, 429, 502, 200, 0]) {
    const h = harness();
    await h.select(); h.type("goal"); h.send(); await h.tick();
    h.reply = () => {
      if (!status) throw Error("offline");
      return Response.json(status === 200 ? { source: "model", task: "CLARIFY", status: "EMPTY_RESPONSE", options: [] }
        : { error: { code: "UNKNOWN_OUTCOME" } }, { status });
    };
    h.type("clarify"); h.send(); await h.tick();
    assert.equal(h.calls.length, 2);
    assert.equal(h.calls[1].redirect, "error");
    assert.equal(h.get("bdi"), undefined);
    assert.equal(h.submit().children[0], "生成计划");
  }
});

test("new chat, pagehide, changed scope and lost permissions discard even a late successful response", async () => {
  for (const change of [
    h => h.click("新会话"), h => h.win.dispatchEvent(new Event("pagehide")),
    h => h.session.workspaceId = "other", h => h.session.userId = "other", h => h.session.sessionId++,
    h => h.session.permissionsFailed = true, h => h.session.permissions = [], h => h.session.connected = false,
  ]) {
    const h = harness();
    await h.select(); h.type("goal"); h.send(); await h.tick();
    let finish;
    const original = h.reply;
    h.reply = () => new Promise(resolve => { finish = () => resolve(original()); });
    h.type("followup"); h.send();
    const session = { ...h.session };
    change(h); h.render();
    Object.assign(h.session, session, { permissionsFailed: false });
    finish(); await h.tick();
    assert.ok(h.calls[1].signal.aborted);
    assert.equal(h.get("input").value, "");
    assert.equal(h.get("bdi"), undefined);
    assert.equal(h.submit().children[0], "生成计划");
    assert.equal(h.calls.length, 2);
  }
});
