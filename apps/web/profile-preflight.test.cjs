// Offline interactions with the experiment page, workspace hook and preview UI.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

function compile(file) {
  const { outputText } = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
    fileName: file, compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
  });
  const run = new Function("exports", "require", outputText);
  return mocks => {
    const exports = {};
    run(exports, name => mocks[name] ?? (name.startsWith("react") ? require(name) : {}));
    return exports;
  };
}

const page = compile("app/evaluations/experiments/page.tsx");
const preflight = compile("app/evaluations/experiments/profile-preflight.tsx");
const workspace = compile("hooks/use-workspace-data.ts");
const adapter = compile("lib/api/evaluation.ts");
const published = id => ({ id, status: "PUBLISHED", revision: 1 });
const options = [published("v1"), published("v2"), { id: "draft", status: "DRAFT" },
  { id: "revoked", status: "REVOKED" }, { ...published("foreign"), workspace_id: "other" }];
const policy = "Execution policy", profile = "Scoring profile", turns = "Interactive task evaluator";

async function form(overrides = {}, locale = "en-US") {
  const session = { connected: true, workspaceId: "ws", userId: "user", sessionId: 1,
    permissions: ["evaluation_manage", "workspace_read"] };
  const checks = [], posts = [];
  const api = {
    async listExperiments() { return { items: [], total: 0 }; },
    async listDatasets() { return { items: [{ id: "dataset" }, { id: "second" }] }; },
    async listDatasetVersions() { return [published("version"), published("next"), options[2]]; },
    async listExecutionPolicyVersions() { return options; },
    async listEvaluationProfiles() { return options; },
    previewEvaluationProfile: adapter({ "@/lib/api/client": { apiRequest(url, _, { method, body, signal }) {
      // Resolve even aborted requests to exercise the stale-response guard.
      return new Promise((resolve, reject) => checks.push({
        method, url, body, signal, reject,
        finish(data = {}) {
          resolve({ compatible: true, split: body.split, mode: body.profile_version_id ? "profile" : "native",
            categories: ["TOOL"], reasons: [], recommended: ["TOOL_CALL"], ...data });
        },
      }));
    } } }).previewEvaluationProfile,
    async createExperiment(_, body) { posts.push(body); return { id: "created" }; },
    ...overrides,
  };
  const hooks = [];
  let index, tree, dirty, effects;
  const changed = (n, deps) => !hooks[n] || deps.some((d, j) => !Object.is(d, hooks[n].deps[j]));
  const mocks = {
    react: {
      ...React,
      useState(initial) {
        const n = index++;
        if (!(n in hooks)) hooks[n] = initial;
        return [hooks[n], value => {
          const next = typeof value === "function" ? value(hooks[n]) : value;
          if (!Object.is(hooks[n], next)) dirty = true;
          hooks[n] = next;
        }];
      },
      useRef(value) { return hooks[index++] ??= { current: value }; },
      useCallback(fn, deps) {
        const n = index++;
        if (changed(n, deps)) hooks[n] = { deps, fn };
        return hooks[n].fn;
      },
      useEffect(fn, deps) {
        const n = index++;
        if (changed(n, deps)) effects.push(() => {
          hooks[n]?.cleanup?.();
          hooks[n] = { deps, cleanup: fn() };
        });
      },
    },
    "next/navigation": { useRouter: () => ({ push() {} }) },
    "next/link": "a",
    "@/components/ui/select": "select",
    "@/components/ui/states": { ErrorState: "error-state" },
    "@/lib/api/client": { toApiError: error => error },
    "@/lib/api/evaluation": api,
    "@/lib/api/models": {
      async listModelProfiles() {
        return [{ workspace_id: "ws", enabled: true, id: "judge", provider_credential_id: "active", model: "test" }];
      },
      async listProviderCredentials() {
        return [{ workspace_id: "ws", enabled: true, id: "active", provider: "offline" }];
      },
    },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale, t: String, purposeLabel: String }) },
  };
  mocks["@/hooks/use-workspace-data"] = workspace(mocks);
  const Preview = (mocks["./profile-preflight"] = preflight(mocks)).default;
  const Page = page(mocks).default;
  async function render() {
    let passes = 0;
    do {
      assert.ok(++passes < 20, "unstable effect");
      index = 0; dirty = false; effects = [];
      tree = Page();
      for (const effect of effects) effect();
      await new Promise(resolve => setImmediate(resolve));
    } while (dirty);
  }
  function* nodes(node) {
    if (Array.isArray(node)) for (const child of node) yield* nodes(child);
    if (!React.isValidElement(node)) return;
    yield node;
    yield* nodes(node.props.children);
    yield* nodes(node.props.actions);
  }
  const find = (type, match = () => true) =>
    [...nodes(tree)].find(n => n.type === type && match(n.props))?.props;
  const select = key => find("select", p => p.ariaLabel === key || p.options.some(o => o.value === key));
  const choose = async (key, id) => { select(key).onChange(id); await render(); };
  const toggle = async () => { find("button").onClick(); await render(); };
  const button = () => find("button", p => p.type === "submit");
  const preview = () => find(Preview);
  const markup = () => preview() ? renderToStaticMarkup(React.createElement(Preview, preview())) : "";
  const submit = async () => find("form").onSubmit({ preventDefault() {} });
  const blocked = async () => {
    assert.equal(button().disabled, true);
    await submit();
    assert.equal(posts.length, 0);
  };
  await render();
  await toggle();
  find("input", p => p.required).onChange({ target: { value: "Offline" } });
  await choose("dataset", "dataset");
  assert.equal(checks.length, 0);
  assert.deepEqual(select("version").options.map(o => o.value), ["", "version", "next"]);
  await choose("version", "version");
  return { session, posts, checks, select, find, choose, render, toggle, button, preview, markup, submit, blocked };
}

test("only published options, no automatic first policy, native preview gates click and Enter", async () => {
  const f = await form();
  for (const label of [policy, profile]) {
    assert.equal(f.select(label).value, "");
    assert.deepEqual(f.select(label).options.map(o => o.value), ["", "v1", "v2"]);
  }
  assert.deepEqual(f.checks[0].body, { dataset_version_id: "version", split: "DEV", profile_version_id: null });
  assert.equal(f.checks[0].method, "POST");
  assert.equal(f.checks[0].url, "/api/v1/workspaces/ws/evaluation/profile-preflight");
  await f.blocked();
  f.checks[0].finish();
  await f.render();
  assert.match(f.markup(), /Tool use.*\/evaluations\/platform.*holdout exposure.*judge calibration/);
  assert.equal(f.button().disabled, false);
  await f.submit();
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].profile_version_id, null);
  assert.equal(f.posts[0].execution_policy_version_id, null);
  assert.equal(Object.hasOwn(f.posts[0], "interactive_version"), false);
});

test("profile and interactive version follow the exact preview, including A-B-A races", async () => {
  const f = await form();
  await f.choose(profile, "v1");
  await f.choose(profile, "v2");
  await f.choose(profile, "v1");
  assert.equal(f.checks.length, 4);
  for (const request of f.checks.slice(0, 3)) assert.equal(request.signal.aborted, true);
  f.checks[1].finish();
  await f.render();
  await f.blocked();
  f.checks[3].finish({ compatible: false, reasons: ["INTERACTIVE_VERSION_MISMATCH"] });
  await f.render();
  assert.match(f.markup(), /Match the interactive/);
  await f.blocked();
  await f.choose(turns, "interactive-v2.2");
  assert.deepEqual(f.checks[4].body, { dataset_version_id: "version", split: "DEV",
    profile_version_id: "v1", interactive_version: "interactive-v2.2" });
  await f.blocked();
  f.checks[4].finish();
  f.checks[2].reject(new Error("late failure"));
  await f.render();
  await f.choose(policy, "revoked");
  await f.blocked();
  await f.choose(policy, "v2");
  assert.equal(f.checks.length, 5);
  await f.submit();
  assert.equal(f.posts[0].execution_policy_version_id, "v2");
  assert.equal(f.posts[0].profile_version_id, "v1");
  assert.equal(f.posts[0].interactive_version, "interactive-v2.2");
});

test("holdout switches invalidate development results, hide even unexpected metadata and preserve budget checks", async () => {
  const f = await form();
  f.checks[0].finish();
  await f.render();
  await f.choose("DEVELOPMENT", "HOLDOUT_VALIDATION");
  assert.equal(f.checks[1].body.split, "HOLDOUT");
  assert.doesNotMatch(f.markup(), /Tool use|\/platform/);
  f.checks[1].finish();
  await f.render();
  assert.doesNotMatch(f.markup(), /Tool use|Tool call|\/platform|TOOL/);
  await f.blocked();
  f.find("input", p => p.type === "number").onChange({ target: { value: "2" } });
  await f.render();
  await f.submit();
  assert.deepEqual(f.posts[0].budget_policy, { holdout_max_exposures: 2 });
});

test("failed catalogs have independent retries, remain distinct from empty lists and never auto-select", async () => {
  let policies = 0, profiles = 0;
  const f = await form({
    async listExecutionPolicyVersions() {
      if (!policies++) throw { code: "POLICIES_OFFLINE" };
      return options;
    },
    async listEvaluationProfiles() {
      if (!profiles++) throw { code: "PROFILES_OFFLINE" };
      return [];
    },
  });
  const error = code => f.find("error-state", p => p.code === code);
  assert.ok(error("POLICIES_OFFLINE"));
  error("PROFILES_OFFLINE").onRetry();
  await f.render();
  assert.equal(error("PROFILES_OFFLINE"), undefined);
  assert.deepEqual([policies, profiles], [1, 2]);
  error("POLICIES_OFFLINE").onRetry();
  await f.render();
  assert.equal(error("POLICIES_OFFLINE"), undefined);
  assert.equal(f.select(policy).value, "");
  assert.deepEqual(f.select(profile).options.map(o => o.value), [""]);
  f.checks[0].finish();
  await f.render();
  assert.equal(f.button().disabled, false);
  await f.choose(profile, "draft");
  await f.blocked();
  assert.equal(f.checks.length, 1);
});

test("judge opt-in is separate from static checks and still requires a matching model", async () => {
  const f = await form({ async listPricingSnapshots() { return []; } });
  f.checks[0].finish();
  await f.render();
  await f.choose("Single model judge", "answer-quality-veto");
  await f.blocked();
  await f.choose("Judge model profile", "judge");
  assert.equal(f.checks.length, 1);
  await f.submit();
  assert.equal(f.posts[0].judge_model_profile_id, "judge");
  assert.equal(f.posts[0].judge_rubric, "answer-quality-veto");
});

test("a permission change with management retained never previews the former profile under the new scope", async () => {
  const f = await form({ async listPricingSnapshots() { return []; } });
  await f.choose(policy, "v1");
  await f.choose(profile, "v2");
  await f.choose("Single model judge", "answer-quality");
  await f.choose("Judge model profile", "judge");
  const count = f.checks.length;
  f.session.permissions = ["evaluation_manage"];
  await f.render();
  assert.equal(f.checks.length, count + 1);
  assert.equal(f.checks.at(-1).body.profile_version_id, null);
  assert.equal(f.select(profile).value, "");
  assert.equal(f.select(policy).value, "");
  assert.equal(f.select("Single model judge"), undefined);
  f.checks[count - 1].finish();
  await f.render();
  await f.blocked();
  f.checks.at(-1).finish();
  await f.render();
  await f.submit();
  assert.equal(Object.hasOwn(f.posts[0], "judge_model_profile_id"), false);
});

test("failed or mismatched previews require a retry, never show server text, and never submit automatically", async () => {
  const f = await form();
  f.checks[0].reject(new Error("PRIVATE"));
  for (const result of [{ split: "HOLDOUT" }, { mode: "profile" }, { reasons: null }, {}]) {
    await f.render();
    await f.blocked();
    assert.match(f.markup(), /Retry check/);
    assert.doesNotMatch(f.markup(), /PRIVATE/);
    f.preview().onRetry();
    await f.render();
    await f.blocked();
    f.checks.at(-1).finish(result);
  }
  await f.render();
  assert.equal(f.posts.length, 0);
  assert.equal(f.button().disabled, false);
});

test("Chinese mismatch reasons are actionable, unknown identifiers are not presented as supported", async () => {
  const f = await form({}, "zh-CN");
  f.checks[0].finish({ compatible: false, categories: ["TOOL", "PRIVATE"], recommended: ["TOOL_CALL", "PRIVATE"],
    reasons: ["INCOMPATIBLE_SCORER", "NO_TASK_CRITERION", "CLOSED_EVIDENCE_REQUIRED",
      "INTERACTIVE_VERSION_MISMATCH", "MISSING_REFERENCE", "UNSUPPORTED_CATEGORY", "PRIVATE"] });
  await f.render();
  await f.blocked();
  const html = f.markup();
  for (const part of ["评分器", "判定任务", "限定证据", "交互任务评分版本", "参考答案", "不支持",
    "工具调用", "不消耗留出集", "不代表裁判已校准", "/evaluations/platform"]) assert.ok(html.includes(part), part);
  assert.doesNotMatch(html, /PRIVATE|INCOMPATIBLE_SCORER/);
  assert.match(html, /href="\/evaluations\/platform\?recipe=TOOL_CALL">工具调用<\/a>/);
});

const recipes = [
  "FACT_QA", "RESEARCH_QA", "RESEARCH_TEAM", "CLOSED_EVIDENCE", "RETRIEVAL", "FACT_VERIFICATION", "REFUSAL_TEXT",
  "TOOL_CALL", "APPROVAL", "MULTI_STEP", "SUPPORT_TICKETS", "INTERACTIVE", "INTERACTIVE_TURNS", "FAILURE", "PREFIX_REGRESSION",
];
for (const locale of ["en-US", "zh-CN"]) {
  test(`${locale} provides localized links for 15 native recipes and nothing else in URLs`, async () => {
    const f = await form({}, locale);
    f.checks[0].finish({
      recommended: [...recipes, "TOOL_CALL", "CODE_AGENT", "APPROVAL&dataset_id=PRIVATE", "__proto__", "toString"],
      categories: ["TOOL", "PRIVATE question"],
    });
    await f.render();
    const html = f.markup();
    const links = [...html.matchAll(/<a href="([^"]+)">([^<]+)<\/a>/g)];
    assert.deepEqual(links.map(match => match[1]), recipes.map(key => "/evaluations/platform?recipe=" + key));
    assert.equal(links[recipes.indexOf("RESEARCH_TEAM")][2], locale === "zh-CN" ? "协作研究" : "Team research");
    for (const [, , text] of links) {
      assert.match(text, locale === "zh-CN" ? /[\u4e00-\u9fff]/ : /[a-z]/);
      assert.doesNotMatch(text, /_/);
    }
    assert.doesNotMatch(html, /PRIVATE|CODE_AGENT|__proto__|toString/);
    await f.choose("version", "next");
    f.checks.at(-1).finish({ recommended: ["unknown/PRIVATE"] });
    await f.render();
    assert.match(f.markup(), /href="\/evaluations\/platform"/);
    assert.doesNotMatch(f.markup(), /PRIVATE|recipe=/);
  });
}

test("changing versions and datasets or closing the form retires the old decision", async () => {
  const f = await form();
  f.checks[0].finish();
  await f.render();
  await f.choose("version", "next");
  await f.blocked();
  assert.equal(f.checks[1].body.dataset_version_id, "next");
  await f.choose("dataset", "second");
  assert.equal(f.checks[1].signal.aborted, true);
  f.checks[1].finish();
  await f.render();
  assert.equal(f.preview(), undefined);
  await f.blocked();
  await f.choose("version", "version");
  const current = f.checks.at(-1);
  await f.toggle();
  assert.equal(current.signal.aborted, true);
  current.finish();
  await f.toggle();
  await f.blocked();
  assert.notEqual(f.checks.at(-1), current);
});

for (const change of [{ workspaceId: "second-workspace" }, { sessionId: 2 }, { userId: "other-user" },
  { permissions: ["workspace_read"] }, { connected: false }]) {
  test(`changing ${Object.keys(change)[0]} retires outstanding previews and clears the form`, async () => {
    const f = await form();
    await f.choose(policy, "v1");
    await f.choose(profile, "v2");
    const previous = f.checks.at(-1);
    const session = { ...f.session };
    Object.assign(f.session, change);
    await f.render();
    assert.equal(previous.signal.aborted, true);
    assert.equal(f.find("form"), undefined);
    previous.finish();
    Object.assign(f.session, session);
    await f.render();
    await f.toggle();
    assert.equal(f.select(policy).value, "");
    assert.equal(f.select(profile).value, "");
    assert.equal(f.select("dataset").value, "");
    assert.equal(f.preview(), undefined);
    await f.blocked();
  });
}
