// Offline page interactions with real page, workspace hook and API serializers.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { randomUUID } = require("node:crypto");

const workspace_id = randomUUID(), modelId = randomUUID(), otherId = randomUUID(), priceId = randomUUID();
const base = { workspace_id, enabled: true, model: "alpha", provider_credential_id: "active" };
const price = { workspace_id, id: priceId, provider: "vendor", model: "alpha", name: "Dev" };
const compiled = new Map();

async function form(locale = "en-US", report) {
  const session = { connected: true, workspaceId: workspace_id, sessionId: 1,
    permissions: ["evaluation_manage", "workspace_read"] };
  const requests = [], posts = [], hooks = [];
  let i, tree, effects;
  // Run effects after render, preserving dependency identities across interactions.
  function memo(fn, deps) {
    const n = i++;
    if (!hooks[n] || deps.some((d, j) => d !== hooks[n].deps[j])) hooks[n] = { deps, fn };
    return hooks[n].fn;
  }
  const mocks = {
    react: { ...React,
      useState(value) {
        const n = i++;
        if (!(n in hooks)) hooks[n] = value;
        return [hooks[n], next => { hooks[n] = typeof next === "function" ? next(hooks[n]) : next; }];
      },
      useRef(value) { return hooks[i++] ??= { current: value }; },
      useCallback: memo,
      useEffect(fn, deps) { if (memo(fn, deps) === fn) effects.push(fn); },
    },
    "next/navigation": { useRouter: () => ({ push() {} }) },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale, t: String, purposeLabel: String, formatDateTime: String }) },
    "@/lib/api/client": { toApiError: e => e, async apiRequest(url, _, opts) {
      if (opts?.method === "POST") {
        assert.ok(url.endsWith("/evaluation/experiments"));
        posts.push(opts.body);
        return { id: "created" };
      }
      requests.push(url);
      if (url.endsWith("/calibration-runs/run%2F1/diagnostics") ||
          url.endsWith("/calibration-runs/run%2F1/diagnostics?include_overlap=true")) return report;
      if (url.endsWith("/model-profiles")) return [
        { ...base, id: modelId }, { ...base, id: otherId, model: "beta" },
        { ...base, id: "disabled", enabled: false }, { ...base, id: "bad", provider_credential_id: "off" },
        { ...base, id: "foreign", workspace_id: "other" },
      ];
      if (url.endsWith("/provider-credentials")) return [
        { workspace_id, id: "active", provider: "vendor", enabled: true },
        { workspace_id, id: "off", provider: "vendor", enabled: false },
      ];
      if (url.endsWith("/pricing-snapshots")) return [
        price, { ...price, id: "wrong", provider: "different" },
        { ...price, id: "other", workspace_id: "other" }, { ...price, id: "wrong-model", model: "gamma" },
      ];
      if (url.endsWith("/versions")) return [{ id: "published", status: "PUBLISHED" }];
      if (url.includes("/datasets?")) return [{ id: "dataset", name: "Synthetic" }];
      return [];
    } },
  };
  function load(file) {
    if (!compiled.has(file)) {
      const code = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
        fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
          jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
      }).outputText;
      compiled.set(file, new Function("exports", "require", code));
    }
    const exports = {};
    compiled.get(file)(exports, key => mocks[key] ?? (key.startsWith("react") ? require(key) :
      new Proxy({ __esModule: true }, { get: (o, k) => o[k] ?? String(k) })));
    return exports;
  }
  for (const file of ["lib/api/tenancy", "lib/api/models", "lib/api/evaluation", "hooks/use-workspace-data"])
    mocks["@/" + file] = load(file + ".ts");
  const Page = load(report ? "components/evaluation/calibration-diagnostics.tsx" : "app/evaluations/experiments/page.tsx").default;
  async function render() {
    for (let pass = 0; pass < 2; pass++) {
      i = 0; effects = []; tree = Page({ runId: "run/1" });
      for (const effect of effects) effect();
      await new Promise(resolve => setImmediate(resolve));
    }
  }
  function* nodes(node) {
    if (Array.isArray(node)) { for (const child of node) yield* nodes(child); }
    if (!React.isValidElement(node)) return;
    yield node;
    yield* nodes(node.props.children);
    yield* nodes(node.props.actions);
  }
  const find = predicate => [...nodes(tree)].find(predicate)?.props;
  const select = label => find(n => n.props.ariaLabel === label);
  const choose = async (label, id) => { select(label).onChange(id); await render(); };
  const submit = async () => find(n => n.type === "form").onSubmit({ preventDefault() {} });
  const toggle = async () => { find(n => n.type === "button").onClick(); await render(); };
  const text = () => require("react-dom/server").renderToStaticMarkup(tree).replace(/<[^>]+>/g, "");
  await render();
  if (report) return { requests, text, posts,
    legacy: () => mocks["@/lib/api/evaluation"].getCalibrationDiagnostics(session, "run/1"),
    markup: () => require("react-dom/server").renderToStaticMarkup(tree),
    async expand() {
    find(n => n.type === "details").onToggle({ currentTarget: { open: true } });
    await render();
  } };
  await toggle();
  find(n => n.type === "input" && n.props.required).onChange({ target: { value: "Offline" } });
  find(n => n.props.options?.some(o => o.value === "dataset")).onChange("dataset");
  await render();
  find(n => n.props.options?.some(o => o.value === "published")).onChange("published");
  await render();
  return { session, requests, posts, select, choose, submit, toggle, render, find };
}

const rubric = "Single model judge", model = "Judge model profile", pricing = "Judge pricing snapshot (optional)";
const judgeFields = body => Object.fromEntries(Object.entries(body).filter(([k]) => k.startsWith("judge_")));

test("default submission neither fetches judge catalogs nor sends judge fields", async () => {
  const f = await form();
  assert.equal(f.select(rubric).value, "");
  assert.equal(f.requests.some(url => /model-profiles|provider-credentials|pricing-snapshots/.test(url)), false);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), {});
});

test("strict veto requires a model and accepts only its exact workspace/provider/model price", async () => {
  const f = await form();
  await f.choose(rubric, "answer-quality-veto");
  await f.submit();
  assert.equal(f.posts.length, 0);
  assert.deepEqual(f.select(model).options.map(o => o.value), ["", modelId, otherId]);
  await f.choose(model, modelId);
  assert.deepEqual(f.select(pricing).options.map(o => o.value), ["", priceId]);
  await f.choose(pricing, "wrong");
  await f.submit();
  assert.equal(f.posts.length, 0);
  await f.choose(pricing, priceId);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), { judge_rubric: "answer-quality-veto",
    judge_model_profile_id: modelId, judge_pricing_ids: [priceId] });
});

test("action history binds a distinct rubric and matching price", async () => {
  const f = await form();
  await f.choose(rubric, "action-history-veto");
  await f.choose(model, modelId);
  await f.choose(pricing, priceId);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), { judge_rubric: "action-history-veto",
    judge_model_profile_id: modelId, judge_pricing_ids: [priceId] });
});

test("required facts explains eligibility and veto, then submits only a matching price", async () => {
  const f = await form();
  assert.ok(f.select(rubric).options.some(o => o.value === "required-facts-veto"));
  await f.choose(rubric, "required-facts-veto");
  assert.ok(f.find(n => n.type === "span" && /open-ended.*expected\.required_facts.*frozen reference.*omits or contradicts/.test(n.props.children)));
  await f.choose(model, modelId);
  await f.choose(pricing, "wrong-model");
  await f.submit();
  assert.equal(f.posts.length, 0);
  await f.choose(pricing, priceId);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), { judge_rubric: "required-facts-veto",
    judge_model_profile_id: modelId, judge_pricing_ids: [priceId] });
});

test("workspace change without session change resets rubric, model and price", async () => {
  const f = await form("zh-CN");
  await f.choose("单模型裁判", "required-facts-veto");
  assert.ok(f.find(n => n.type === "span" && /expected\.required_facts.*冻结参考答案.*开放式.*遗漏.*矛盾/.test(n.props.children)));
  await f.choose("裁判模型配置", modelId);
  await f.choose("裁判定价快照（可选）", priceId);
  f.session.workspaceId = randomUUID();
  await f.render();
  assert.equal(f.select("单模型裁判"), undefined);
  assert.equal(f.requests.some(url => url.includes(f.session.workspaceId) && /model-profiles|provider-credentials|pricing-snapshots/.test(url)), false);
  await f.toggle();
  assert.equal(f.select("单模型裁判").value, "");
  await f.choose("单模型裁判", "required-facts-veto");
  assert.equal(f.select("裁判模型配置").value, "");
  assert.equal(f.select("裁判定价快照（可选）"), undefined);
});

const diagnosticsUrl = `/api/v1/workspaces/${workspace_id}/evaluation/calibration-runs/run%2F1/diagnostics`;

test("unparameterized calibration diagnostics retain the legacy URL and projection", async () => {
  const stats = { reject_count: 2, error_pass_count: 0, upper_95: 0.8, evidence: "INSUFFICIENT_SAMPLE" };
  const f = await form("en-US", { metrics: { error_pass_diagnostics: stats }, drift: null });
  assert.deepEqual(await f.legacy(), {
    baseline: stats, drift: undefined, baselineFamilies: undefined, driftFamilies: undefined,
  });
  assert.deepEqual(f.requests, [diagnosticsUrl]);
});

test("calibration details load on demand and separate baseline from drift", async () => {
  const stats = { reject_count: 0, error_pass_count: 0, upper_95: null, evidence: "INSUFFICIENT_SAMPLE" };
  const f = await form("en-US", { samples: ["private"], metrics: { error_pass_diagnostics: stats,
      family_error_pass_diagnostics: { ...stats, reject_count: 1, error_pass_count: 1, upper_95: 1 } },
    drift: { metrics: { error_pass_diagnostics: { ...stats, reject_count: 20, error_pass_count: 1, upper_95: 0.216106 } } } });
  assert.deepEqual(f.requests, []);
  await f.expand();
  assert.deepEqual(f.requests, [diagnosticsUrl + "?include_overlap=true"]);
  assert.match(f.text(), /Baseline.*Human rejections 0.*False passes 0.*—.*INSUFFICIENT_SAMPLE.*Latest drift check.*Human rejections 20.*False passes 1.*21\.6106%/);
  assert.match(f.text(), /By family.*Families with rejections 1.*Families with false passes 1.*100%/);
  assert.doesNotMatch(f.text(), /private/);
});

function overlapReport() {
  const pair = (paired, agreement, cohen_kappa) => ({
    total: 8, paired, coverage: paired / 8, agreement, cohen_kappa, actor: "PRIVATE",
  });
  return {
    review_advisory: "LOW_AGREEMENT", samples: ["PRIVATE"], reviews: { PRIVATE: "PRIVATE" },
    review_overlap: {
      ALL: { total: 16, disputed: { total: 999 } },
      DEV: {
        reviewer_a_vs_b: pair(6, 0.5, 0), model_vs_gold: pair(8, 0.75, 0.5),
        disputed: { total: 3, model_votes: 2, missing_model: 1, model_pass: 1, model_reject: 1,
          model_pass_rate: 0.5, answer: "PRIVATE" },
      },
      HOLDOUT: {
        reviewer_a_vs_b: pair(4, 0.25, -0.5), model_vs_gold: pair(5, 1, null),
        disputed: { total: 3, model_votes: 3, missing_model: 0, model_pass: 0, model_reject: 3,
          model_pass_rate: 0, reviewer_id: "PRIVATE" },
      },
    },
  };
}

test("blind review compares independent denominators, signed kappa and model preferences by split", async () => {
  const f = await form("en-US", overlapReport());
  assert.deepEqual(f.requests, []);
  await f.expand();
  assert.deepEqual(f.requests, [diagnosticsUrl + "?include_overlap=true"]);
  const html = f.markup();
  for (const [label, dev, holdout] of [
    ["Reviewer agreement", "50%", "25%"], ["Reviewer κ", "0", "-0.5"],
    ["Review coverage", "6/8 (75%)", "4/8 (50%)"],
    ["Model agreement with final decision", "75%", "100%"], ["Model vs final κ", "0.5", "—"],
    ["Model coverage", "8/8 (100%)", "5/8 (62.5%)"], ["Review disputes", "3", "3"],
    ["Model pass / reject", "1 / 1", "0 / 3"], ["Model pass share", "50%", "0%"],
    ["Missing predictions", "1", "0"],
  ]) assert.ok(html.includes(`${label}</th><td>${dev}</td><td>${holdout}</td>`), label);
  assert.match(html, /Initial agreement is low.*creator supplied.*do not determine release.*DEV.*HOLDOUT/);
  assert.doesNotMatch(html, /PRIVATE|999|<button|<input|No diagnostics/);
  assert.deepEqual(f.posts, []);
});

test("advisories are localized and missing pairs never imply agreement or model votes", async () => {
  for (const [review_advisory, message] of [
    ["LOW_AGREEMENT", "初审一致性偏低"], ["MISSING_PAIRS", "缺少成对评审结果"],
    ["LOW_SUPPORT", "有效样本不足"], ["REVIEW_ONLY", "仅供复核"],
  ]) {
    const data = overlapReport();
    data.review_advisory = review_advisory;
    delete data.review_overlap.HOLDOUT;
    data.review_overlap.DEV = {
      reviewer_a_vs_b: { paired: 0, total: 3, coverage: 0, agreement: null, cohen_kappa: null },
      model_vs_gold: { paired: 0, total: 0, coverage: null },
      disputed: { total: 0, model_votes: 0, model_pass_rate: null },
    };
    const f = await form("zh-CN", data);
    await f.expand();
    for (const text of [message, "创建者提供", "不代表发布决定", "初审一致率——", "初审 κ——",
      "初审配对覆盖率0/3 (0%)—", "模型与终裁一致率——", "模型通过占比——"]) assert.ok(f.text().includes(text), text);
    assert.doesNotMatch(f.text(), /PRIVATE|undefined|null|NaN|100%/);
  }
});

test("unexpected review text and malformed aggregates stay out of diagnostics", async () => {
  const data = overlapReport();
  data.review_advisory = "PRIVATE";
  data.review_overlap.DEV.disputed.model_pass = "PRIVATE";
  data.review_overlap.DEV.model_vs_gold.agreement = "PRIVATE";
  data.review_overlap.HOLDOUT.reviewer_a_vs_b.cohen_kappa = 1.5;
  data.metrics = { error_pass_diagnostics: { reject_count: "PRIVATE", evidence: "PRIVATE" } };
  const f = await form("en-US", data);
  await f.expand();
  assert.match(f.text(), /Reviewer κ0—.*Model agreement with final decision—100%.*Model pass \/ reject— \/ 1.*Baseline/);
  assert.doesNotMatch(f.markup(), /PRIVATE|NaN|undefined|null/);
});

test("legacy report without diagnostics shows no invented counts", async () => {
  const f = await form("zh-CN", { metrics: {}, drift: null });
  await f.expand();
  assert.match(f.text(), /未提供误放诊断/);
  assert.doesNotMatch(f.text(), /人工拒绝数/);
});

test("model change clears price, standard judge can omit it", async () => {
  const f = await form();
  await f.choose(rubric, "answer-quality");
  await f.choose(model, modelId);
  await f.choose(pricing, priceId);
  await f.choose(model, otherId);
  assert.equal(f.select(pricing).disabled, true);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), { judge_rubric: "answer-quality", judge_model_profile_id: otherId });
});

test("Chinese form clears opt-in after cancel and explicit opt-out", async () => {
  const f = await form("zh-CN");
  await f.choose("单模型裁判", "answer-quality-veto");
  await f.choose("裁判模型配置", modelId);
  await f.toggle();
  await f.toggle();
  assert.equal(f.select("单模型裁判").value, "");
  await f.choose("单模型裁判", "answer-quality");
  await f.choose("裁判模型配置", modelId);
  await f.choose("单模型裁判", "");
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), {});
});

test("permission loss hides controls and clears the judge", async () => {
  const f = await form();
  await f.choose(rubric, "answer-quality-veto");
  await f.choose(model, modelId);
  f.session.permissions = ["evaluation_manage"];
  await f.render();
  assert.equal(f.select(rubric), undefined);
  await f.submit();
  assert.deepEqual(judgeFields(f.posts[0]), {});
});

test("multi-turn checks are opt-in and do not enable an LLM judge", async () => {
  const label = "Interactive task evaluator";
  const legacy = await form();
  assert.equal(legacy.select(label).value, "");
  await legacy.submit();
  assert.equal(Object.hasOwn(legacy.posts[0], "interactive_version"), false);
  const current = await form();
  await current.choose(label, "interactive-v2.2");
  await current.submit();
  assert.equal(current.posts[0].interactive_version, "interactive-v2.2");
  assert.deepEqual(judgeFields(current.posts[0]), {});
});
