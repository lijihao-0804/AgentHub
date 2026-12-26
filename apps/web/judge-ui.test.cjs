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

// CI runs Node 20, which predates Promise.withResolvers.
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function form(locale = "en-US", report, labeling = false, platformRows, onResolved) {
  const session = { connected: true, workspaceId: workspace_id, sessionId: 1,
    permissions: ["evaluation_manage", "workspace_read"] };
  const requests = [], posts = [];
  let i, tree, effects, hooks = [], mountedKey;
  // Run effects after render, preserving dependency identities across interactions.
  function memo(fn, deps) {
    const n = i++;
    if (!hooks[n] || deps.some((d, j) => d !== hooks[n].deps[j])) hooks[n] = { deps, fn };
    return hooks[n].fn;
  }
  const mocks = {
    react: { ...React,
      useState(value) {
        const n = i++, state = hooks;
        if (!(n in state)) state[n] = value;
        return [state[n], next => { state[n] = typeof next === "function" ? next(state[n]) : next; }];
      },
      useRef(value) { return hooks[i++] ??= { current: value }; },
      useCallback: memo,
      useEffect(fn, deps) { if (memo(fn, deps) === fn) effects.push(fn); },
    },
    "next/navigation": { useRouter: () => ({ push() {} }) },
    "./online-inbox-api": { canUseInbox: () => false },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale, t: String, purposeLabel: String, formatDateTime: String }) },
    "@/lib/api/client": { toApiError: e => e, async apiRequest(url, _, opts) {
      if (opts?.method === "POST" && url.endsWith("/evaluation/profile-preflight")) {
        requests.push(url);
        return { compatible: true, reasons: [], categories: [], recommended: [], split: opts.body.split,
          mode: opts.body.profile_version_id ? "profile" : "native" };
      }
      if (opts?.method === "POST") {
        assert.ok(url.endsWith("/evaluation/experiments"));
        posts.push(opts.body);
        return { id: "created" };
      }
      requests.push(url);
      if (platformRows && url.endsWith("/calibration-runs")) return platformRows(url);
      if (url.endsWith("/calibration-runs/run%2F1/diagnostics") ||
          url.endsWith("/calibration-runs/run%2F1/diagnostics?include_overlap=true") ||
          url === reliabilityUrl) return report;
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
  const Page = load(platformRows ? "app/evaluations/platform/page.tsx" :
    report ? "components/evaluation/calibration-diagnostics.tsx" : "app/evaluations/experiments/page.tsx").default;
  async function render() {
    for (let pass = 0; pass < 2; pass++) {
      i = 0; effects = []; tree = Page({ runId: "run/1", labeling, onResolved });
      if (platformRows) {
        if (tree.key !== mountedKey) { mountedKey = tree.key; hooks = []; }
        tree = tree.type(tree.props);
      }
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
  if (platformRows) return { session, requests, render,
    onResolved: () => find(n => n.props.labeling === true)?.onResolved,
    entries: () => [...nodes(tree)].filter(n => typeof n.props.labeling === "boolean")
      .map(n => [n.props.runId, n.props.labeling]),
  };
  if (report) return { requests, text, posts,
    onResolved: () => find(n => n.props.runId === "run/1")?.onResolved,
    legacy: options => mocks["@/lib/api/evaluation"].getCalibrationDiagnostics(session, "run/1", options),
    markup: () => require("react-dom/server").renderToStaticMarkup(tree),
    ballotMounted: () => !!find(n => n.props.runId === "run/1"),
    async expand(open = true) {
    find(n => n.type === "details").onToggle({ currentTarget: { open } });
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

const reliabilityUrl = diagnosticsUrl + "?include_overlap=true&include_reliability=true";
const panel = {
  source: "DECLARED_PANEL", items: 8, families: 4, votes: 16, coverage: 0.75,
  krippendorff_alpha: -0.25, human_pairwise_agreement: 0.5, model_vs_single_agreement: 0.375,
  model_minus_human: -0.125, delta_ci95: [-0.375, 0.125], extra: "PRIVATE",
};

test("overlap alone retains its exact URL and keys even with a newer response", async () => {
  const report = { ...overlapReport(), panel_reliability: panel, recheck_mode: "BOUND_WORKER" };
  const f = await form("en-US", report);
  assert.deepEqual(await f.legacy({ includeOverlap: true }), {
    baseline: undefined, drift: undefined, baselineFamilies: undefined, driftFamilies: undefined,
    reviewOverlap: report.review_overlap, reviewAdvisory: report.review_advisory,
  });
  assert.deepEqual(f.requests, [diagnosticsUrl + "?include_overlap=true"]);
});

test("holdout comparison follows the table with signed percentage points and paired bounds", async () => {
  const f = await form("zh-CN", { ...overlapReport(), panel_reliability: panel });
  assert.deepEqual(f.requests, []);
  await f.expand();
  assert.deepEqual(f.requests, [reliabilityUrl]);
  assert.match(f.text(), /缺少模型预测.*HOLDOUT 基线独立初审.*-12[.]5 个百分点.*按题族配对的 95% 区间/);
  assert.ok(f.text().includes("[-37.5, 12.5] 个百分点"));
  assert.match(f.text(), /模型与单名评者 37[.]5% − 评者间 50%.*8 题 · 4 个留出题族 · 16 票.*α -0[.]25.*75%/);
  assert.match(f.text(), /评测管理权限的创建者声明.*未独立核验身份或资质.*仅供诊断.*不反映最新漂移.*不证明校准当前有效/);
  assert.doesNotMatch(f.text(), /PRIVATE|未提供误放诊断/);
  assert.deepEqual(f.posts, []);
});

test("account-only panel stands alone with zero agreement gap and unavailable estimates", async () => {
  const f = await form("en-US", { panel_reliability: { ...panel, source: "ACCOUNT_ONLY", families: 1,
    krippendorff_alpha: null, delta_ci95: null, model_minus_human: 0,
    model_vs_single_agreement: 1, human_pairwise_agreement: 1, coverage: 1 } });
  await f.expand();
  assert.match(f.text(), /Agreement gap 0 pp.*Paired 95% CI by family —.*α —.*Accounts only.*Diagnostics only/);
  assert.match(f.text(), /source of the model predictions cannot be verified here/);
  assert.doesNotMatch(f.text(), /PRIVATE|No diagnostics|creator|resamples|Recheck method|null|NaN/);
});

test("positive gaps keep zero alpha and a zero interval endpoint visible", async () => {
  const f = await form("zh-CN", { panel_reliability: { ...panel, source: "ACCOUNT_ONLY",
    krippendorff_alpha: 0, model_vs_single_agreement: 0.625, model_minus_human: 0.125, delta_ci95: [0, 0.25] } });
  await f.expand();
  assert.ok(f.text().includes("一致率差 12.5 个百分点 · 按题族配对的 95% 区间 [0, 25] 个百分点"));
  assert.match(f.text(), /Krippendorff α 0 .*仅按账号区分评者/);
  assert.doesNotMatch(f.text(), /创建者声明|未提供误放诊断/);
});

test("a positive point interval from unanimous disagreement carries no superiority claim", async () => {
  const f = await form("zh-CN", { panel_reliability: { ...panel, items: 4, families: 2, votes: 8,
    coverage: 1, krippendorff_alpha: -0.75, human_pairwise_agreement: 0,
    model_vs_single_agreement: 0.5, model_minus_human: 0.5, delta_ci95: [0.5, 0.5] } });
  await f.expand();
  assert.ok(f.text().includes("[50, 50] 个百分点"));
  assert.match(f.text(), /基线预测覆盖率 100%.*半分.*正差值不能证明模型优于专家.*题族相互独立.*仅重采样题族.*评者固定/);
  assert.doesNotMatch(f.text(), /复查方式|管理员声明/);
});

test("assigned recheck modes stand alone and never imply a scheduled check", async () => {
  for (const [mode, zh, en] of [
    ["RECREATE_AT_EXPIRY", "到期须新建校准批次", "Create a new calibration batch at expiry"],
    ["BOUND_WORKER", "已绑定复查执行器，调度状态未知", "A recheck worker is bound. Scheduling status is unknown"],
  ]) {
    for (const [locale, expected] of [["zh-CN", zh], ["en-US", en]]) {
      const f = await form(locale, { recheck_mode: mode });
      await f.expand();
      assert.ok(f.text().includes(expected));
      assert.doesNotMatch(f.text(), /未提供误放诊断|No diagnostics|已调度|is scheduled|Krippendorff/);
      assert.deepEqual(f.requests, [reliabilityUrl]);
      assert.deepEqual(f.posts, []);
    }
  }
});

test("unassigned and historical reports never infer a recheck mode from panel source", async () => {
  for (const recheck_mode of [undefined, null, "PRIVATE"]) {
    const f = await form("en-US", { panel_reliability: panel, recheck_mode });
    await f.expand();
    assert.match(f.text(), /evaluation management permission.*current calibration validity.*positive gap.*independent families/);
    assert.doesNotMatch(f.text(), /Recheck method|PRIVATE/);
  }
});

test("invalid optional panels disappear without hiding the legacy review data", async () => {
  for (const invalid of [null, { source: "PRIVATE" }, { items: 0 }, { families: 9 }, { votes: 15 },
    { votes: 16.5 }, { coverage: 2 }, { krippendorff_alpha: NaN }, { model_minus_human: 0.125 },
    { human_pairwise_agreement: "0.5" }, { model_vs_single_agreement: Infinity },
    { delta_ci95: [0, -1] }, { delta_ci95: [0] }, { delta_ci95: [-2, 0] }, { delta_ci95: [null, 0] }]) {
    const f = await form("en-US", { ...overlapReport(), panel_reliability: invalid && { ...panel, ...invalid } });
    await f.expand();
    assert.match(f.text(), /Reviewer agreement/);
    assert.doesNotMatch(f.text(), /Agreement gap|Krippendorff|PRIVATE/);
  }
});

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
  assert.deepEqual(f.requests, [reliabilityUrl]);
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
  assert.deepEqual(f.requests, [reliabilityUrl]);
  const html = f.markup();
  for (const [label, dev, holdout] of [
    ["Reviewer agreement", "50%", "25%"], ["Reviewer κ", "0", "-0.5"],
    ["Review coverage", "6/8 (75%)", "4/8 (50%)"],
    ["Model agreement with final decision", "75%", "100%"], ["Model vs final κ", "0.5", "—"],
    ["Model coverage", "8/8 (100%)", "5/8 (62.5%)"], ["Review disputes", "3", "3"],
    ["Model pass / reject", "1 / 1", "0 / 3"], ["Model pass share", "50%", "0%"],
    ["Missing predictions", "1", "0"],
  ]) assert.ok(html.includes(`${label}</th><td>${dev}</td><td>${holdout}</td>`), label);
  assert.match(html, /HOLDOUT reviewer κ is below the threshold.*cannot be verified here.*do not determine release.*DEV.*HOLDOUT/);
  assert.doesNotMatch(html, /creator supplied|cannot be estimated/);
  assert.doesNotMatch(html, /PRIVATE|999|<button|<input|No diagnostics/);
  assert.deepEqual(f.posts, []);
});

test("unanimous HOLDOUT review can have undefined κ despite estimable DEV and model κ", async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const data = overlapReport();
    const holdout = data.review_overlap.HOLDOUT;
    holdout.reviewer_a_vs_b = { total: 8, paired: 8, coverage: 1, agreement: 1, cohen_kappa: null };
    holdout.model_vs_gold = { ...holdout.reviewer_a_vs_b, agreement: 0.75, cohen_kappa: 0 };
    holdout.disputed = { total: 0, model_votes: 0, missing_model: 0, model_pass: 0, model_reject: 0, model_pass_rate: null };
    const f = await form(locale, { ...data, panel_reliability: panel });
    await f.expand();
    assert.match(f.text(), locale === "zh-CN"
      ? /无法估计留出集初审 κ.*此处无法核实模型预测的来源.*初审一致率50%100%初审 κ0—/
      : /HOLDOUT reviewer κ cannot be estimated.*cannot be verified here.*Reviewer agreement50%100%Reviewer κ0—/);
    assert.doesNotMatch(f.text(), /偏低|低于要求|agreement is low|below the threshold|创建者提供|creator supplied|PRIVATE/);
  }
});

test("advisories are localized and missing pairs never imply agreement or model votes", async () => {
  for (const [review_advisory, message] of [
    ["LOW_AGREEMENT", "无法估计留出集初审 κ"], ["MISSING_PAIRS", "缺少成对评审结果"],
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
    for (const text of [message, "此处无法核实模型预测的来源", "不代表发布决定", "初审一致率——", "初审 κ——",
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

// Synthetic browser events, real ballot component, API adapter and React HTML.
// Inject the wire and clock per page. No global fetch, storage or credentials.
const ballotUrl = diagnosticsUrl.replace(/diagnostics$/, "blind-packet");
const id = ch => ch.repeat(64);
function packet(stage = "REVIEW", n = 2) {
  return { stage, packet_id: id("a"),
    rubric: { name: "Clarity", version: "v1", dimensions: { Sound: "Check logic" }, reference_required: false },
    samples: Array.from({ length: n }, (_, i) => ({
      slot: id(String(i)), prompt: "Question " + i, answer: "<b>sample</b>", reference: i ? null : "Example",
    })),
  };
}

function ballotPage(locale = "en-US", onResolved) {
  const session = { workspaceId: workspace_id, userId: "alice", accessToken: "synthetic",
    sessionId: 1, connected: true, permissions: ["evaluation_manage"] };
  const wire = [], replies = [], events = new EventTarget();
  let hooks = [], cursor, tree, mounted, cleanup, timeout, delay, now = 1;
  const react = { ...React,
    useState(initial) {
      const slot = cursor++, state = hooks;
      if (!(slot in state)) state[slot] = initial;
      return [state[slot], value => { state[slot] = typeof value === "function" ? value(state[slot]) : value; }];
    },
    useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
    useEffect(effect) { cleanup ??= effect(); },
  };
  const mocks = { react, "react/jsx-runtime": require("react/jsx-runtime"),
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale }) }, "@/lib/api/client": { apiBaseUrl: "" },
  };
  function load(file) {
    const code = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
      fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const exports = {};
    new Function("exports", "require", "window", "document", "fetch", "setTimeout", "clearTimeout", "Date", code)(
      exports, name => mocks[name], events, events, async (url, options) => {
        wire.push({ url, ...options });
        return replies.shift();
      }, (fn, ms) => { timeout = fn; delay = ms; return 1; }, () => { timeout = undefined; }, { now: () => now });
    return exports;
  }
  mocks["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  const Page = load("components/evaluation/calibration-ballot.tsx").default;
  function render() {
    const next = Page({ runId: "run/1", onResolved });
    if (mounted !== next?.key) {
      cleanup?.();
      cleanup = undefined;
      mounted = next?.key;
      hooks = [];
    }
    cursor = 0;
    tree = next && next.type(next.props);
  }
  function* buttons(node) {
    if (Array.isArray(node)) { for (const item of node) yield* buttons(item); }
    if (!React.isValidElement(node)) return;
    if (node.type === "button") yield node.props;
    yield* buttons(node.props.children);
  }
  const button = label => [...buttons(tree)].find(b => b.children === label);
  render();
  return { wire, session, button, render,
    html: () => require("react-dom/server").renderToStaticMarkup(tree),
    reply(value, status = 200) { replies.push({ status, json: async () => value }); },
    defer() { const pending = deferred(); replies.push(pending.promise); return pending.resolve; },
    leave() { events.dispatchEvent(new Event("pagehide")); render(); },
    expire() { now += 15 * 60_000; timeout(); render(); },
    sleep(minutes = 15) { now += minutes * 60_000; },
    wake(name) { events.dispatchEvent(new Event(name)); render(); },
    fire(minutes) { assert.equal(delay, minutes * 60_000); now += delay; timeout(); render(); },
    async click(label) {
      const b = button(label);
      assert.ok(b && !b.disabled, label);
      await b.onClick();
      render();
    },
  };
}

test("platform gates labeling and reports, dropping stale workspace lists even with the same session generation", async () => {
  const rows = [
    { id: "active", status: "LABELING", report_hash: null, blind_packet_available: true },
    { id: "draft", status: "DRAFT", report_hash: null },
    { id: "final", status: "CALIBRATED", report_hash: "hash" },
    { id: "rejected", status: "REJECTED", report_hash: "hash2" },
    { id: "legacy", status: "LABELING", report_hash: null, blind_packet_available: false },
    { id: "missing", status: "LABELING", report_hash: null },
    { id: "malformed", status: "LABELING", report_hash: null, blind_packet_available: "true" },
    { id: "inactive", status: "DRAFT", report_hash: null, blind_packet_available: true },
  ];
  const old = deferred();
  let current = rows;
  const p = await form("en-US", null, false, url => url.includes("/workspaces/B/") ? old.promise : current);
  assert.deepEqual(p.entries(), [["active", true], ["final", false], ["rejected", false]]);
  p.session.permissions = ["workspace_read"];
  await p.render();
  assert.deepEqual(p.entries(), []);
  p.session.permissions = ["evaluation_manage"];
  p.session.workspaceId = "B";
  await p.render();
  assert.deepEqual(p.entries(), []);
  current = [rows[2]];
  p.session.workspaceId = workspace_id;
  await p.render();
  old.resolve(rows);
  await p.render();
  assert.deepEqual(p.entries(), [["final", false]]);
  p.session.connected = false;
  await p.render();
  assert.deepEqual(p.entries(), []);
  assert.ok(p.requests.every(url => !/blind-packet|diagnostics/.test(url)));
});

test("labeling disclosure unmounts the ballot on collapse without requesting diagnostics", async () => {
  const f = await form("en-US", {}, true);
  assert.equal(f.ballotMounted(), false);
  await f.expand();
  assert.equal(f.ballotMounted(), true);
  await f.expand(false);
  assert.equal(f.ballotMounted(), false);
  await f.expand();
  assert.equal(f.ballotMounted(), true);
  assert.deepEqual(f.requests, []);
});

test("blind ballot loads only on request, escapes text, revises votes and confirms once", async () => {
  const p = ballotPage();
  assert.deepEqual(p.wire, []);
  p.reply(packet());
  await p.click("Load blind ballot");
  assert.equal(p.wire[0].url, ballotUrl);
  assert.equal(p.wire[0].cache, "no-store");
  assert.equal(p.wire[0].redirect, "error");
  assert.match(p.html(), /Check logic.*Question 0.*&lt;b&gt;sample&lt;\/b&gt;.*Example/);
  assert.doesNotMatch(p.html(), /[a-f0-9]{64}/);
  await p.click("Pass");
  assert.ok(p.button("Review submission").disabled);
  await p.click("Next");
  assert.doesNotMatch(p.html(), /Example/);
  await p.click("Pass");
  await p.click("Review submission");
  await p.click("Go back");
  await p.click("Previous");
  await p.click("Reject");
  await p.click("Review submission");
  assert.equal(p.wire.length, 1);
  const resolve = p.defer();
  const send = p.button("Confirm submission").onClick;
  const pending = send();
  await send();
  assert.equal(p.wire.length, 2);
  assert.equal(p.wire[1].url, ballotUrl);
  assert.equal(p.wire[1].method, "POST");
  assert.deepEqual(JSON.parse(p.wire[1].body), { packet_id: id("a"), labels: { [id("0")]: "REJECT", [id("1")]: "PASS" } });
  resolve({ status: 201, json: async () => ({ accepted: true }) });
  await pending;
  p.render();
  assert.match(p.html(), /Submitted/);
  assert.doesNotMatch(p.html(), /Question|Clarity|Confirm submission/);
});

test("blank historical rubric descriptions display a localized fallback without editing the packet", async () => {
  for (const [locale, load, fallback] of [
    ["zh-CN", "领取盲评题组", "未提供"], ["en-US", "Load blind ballot", "Not provided"],
  ]) {
    const p = ballotPage(locale);
    const old = packet();
    old.rubric.dimensions = { Logic: "", Detail: "  ", Other: "Check facts" };
    p.reply(old);
    await p.click(load);
    const html = p.html();
    assert.equal(html.split(fallback).length - 1, 2);
    assert.match(html, /Check facts/);
    assert.doesNotMatch(html, /<input|<textarea|contenteditable/i);
    assert.deepEqual(old.rubric.dimensions, { Logic: "", Detail: "  ", Other: "Check facts" });
    assert.equal(p.wire.length, 1);
  }
  const p = ballotPage();
  const invalid = packet();
  invalid.rubric.dimensions = { Logic: null };
  p.reply(invalid);
  await p.click("Load blind ballot");
  assert.doesNotMatch(p.html(), /Question|Clarity/);
});

test("accepted adjudication refreshes the platform list once and leaves the report unopened", async () => {
  for (const status of ["CALIBRATED", "REJECTED"]) {
    let rows = [{ id: "run/1", status: "LABELING", report_hash: null, blind_packet_available: true }];
    const platform = await form("en-US", null, false, () => rows);
    const detail = await form("en-US", {}, true, undefined, platform.onResolved());
    await detail.expand();
    const p = ballotPage("en-US", detail.onResolved());
    p.reply(packet("RESOLVE", 0));
    await p.click("Load blind ballot");
    await p.click("Review submission");
    rows = [{ id: "run/1", status, report_hash: "hash" }];
    p.reply({ accepted: true }, 201);
    await p.click("Confirm submission");
    await platform.render();
    assert.deepEqual(platform.entries(), [["run/1", false]]);
    assert.equal(platform.requests.filter(url => url.endsWith("/calibration-runs")).length, 2);
    assert.deepEqual(detail.requests, []);
    assert.equal(p.wire.length, 2);
  }
});

test("initial review, conflict and unconfirmed adjudication do not trigger a list refresh", async () => {
  for (const [stage, status, accepted] of [["REVIEW", 201, true], ["RESOLVE", 409, true], ["RESOLVE", 201, false]]) {
    let refreshes = 0;
    const p = ballotPage("en-US", async () => { refreshes++; });
    p.reply(packet(stage, 1));
    await p.click("Load blind ballot");
    await p.click("Pass");
    await p.click("Review submission");
    p.reply({ accepted }, status);
    await p.click("Confirm submission");
    assert.equal(refreshes, 0);
    assert.equal(p.wire.length, 2);
    assert.match(p.html(), stage === "REVIEW" ? /Submitted/ : status === 409 ? /no longer valid/ : /Status unconfirmed/);
  }
});

test("WAIT reveals neither assignment nor whether another reviewer is pending", async () => {
  const p = ballotPage("en-US");
  p.reply(packet("WAIT", 0));
  await p.click("Load blind ballot");
  assert.match(p.html(), /No ballot is available.*does not confirm a previous submission or the end of the batch/);
  assert.doesNotMatch(p.html(), /Waiting for|assigned|finished|Question|Clarity/);
  assert.ok(p.button("Reload ballot"));
});

test("仲裁仅提交分歧，零分歧仍须确认，无任务和结束均不可提交", async () => {
  const p = ballotPage("zh-CN");
  for (const stage of ["WAIT", "DONE"]) {
    p.reply(packet(stage, 0));
    await p.click(stage === "WAIT" ? "领取盲评题组" : "重新加载题组");
    assert.match(p.html(), stage === "WAIT" ? /当前无可提交的任务.*无法确认上次提交是否成功或本轮是否结束/ : /本轮校准已结束/);
    assert.doesNotMatch(p.html(), /Question|Clarity|等待其他评审|核对提交|确认提交/);
    assert.equal(Boolean(p.button("重新加载题组")), stage === "WAIT");
  }
  assert.equal(p.wire.length, 2);
  for (const n of [0, 1]) {
    const calls = [];
    const q = ballotPage("zh-CN", async (...args) => { calls.push(args); });
    q.reply(packet("RESOLVE", n));
    await q.click("领取盲评题组");
    assert.match(q.html(), /分歧仲裁/);
    if (n) await q.click("通过");
    await q.click("核对提交");
    assert.equal(q.wire.length, 1);
    q.reply({ accepted: true }, 201);
    await q.click("确认提交");
    assert.deepEqual(JSON.parse(q.wire[1].body).labels, n ? { [id("0")]: "PASS" } : {});
    assert.match(q.html(), /已提交/);
    assert.deepEqual(calls, [[]]);
  }
});

test("expired, mismatched and uncertain votes clear without retry or automatic stage change", async () => {
  const p = ballotPage();
  for (const status of [409, 401, 403, 500, 200, 201]) {
    p.reply(packet("REVIEW", 1));
    await p.click(status === 409 ? "Load blind ballot" : "Reload ballot");
    await p.click("Pass");
    await p.click("Review submission");
    const before = p.wire.length;
    p.reply({ accepted: false, error: "PRIVATE" }, status);
    await p.click("Confirm submission");
    assert.equal(p.wire.length, before + 1);
    if (status === 409) assert.match(p.html(), /no longer valid/);
    assert.doesNotMatch(p.html(), /Question|Clarity|PRIVATE|Confirm submission/);
  }
  p.reply(packet("RESOLVE", 1));
  await p.click("Reload ballot");
  assert.ok(p.button("Review submission").disabled);
  await p.click("Close and clear");
  assert.doesNotMatch(p.html(), /Question/);
});

test("ballot rejects duplicate slots, clears on expiry, exit and changes of scope, ignores late GET", async () => {
  const p = ballotPage();
  const bad = packet();
  bad.samples[1].slot = bad.samples[0].slot;
  p.reply(bad);
  await p.click("Load blind ballot");
  assert.doesNotMatch(p.html(), /Question/);
  p.reply(packet());
  await p.click("Reload ballot");
  p.expire();
  assert.doesNotMatch(p.html(), /Question/);
  p.reply(packet());
  await p.click("Reload ballot");
  p.leave();
  for (const change of [{ userId: "bob" }, { workspaceId: "other" }, { sessionId: 7 }]) {
    p.reply(packet());
    await p.click("Load blind ballot");
    await p.click("Reject");
    Object.assign(p.session, change);
    p.render();
    assert.doesNotMatch(p.html(), /Question|Clarity/);
  }
  const resolve = p.defer();
  const pending = p.click("Load blind ballot");
  p.render();
  await p.click("Close and clear");
  assert.ok(p.wire.at(-1).signal.aborted);
  resolve({ status: 200, json: async () => packet() });
  await pending;
  assert.doesNotMatch(p.html(), /Question/);
  p.session.permissions = [];
  p.render();
  assert.equal(p.html(), "");
});

test("late GET and POST cannot repopulate a timed-out ballot or cross a workspace switch", async () => {
  for (const switchWorkspace of [true, false]) for (const stage of ["REVIEW", "RESOLVE", null]) {
    const submitting = stage !== null;
    let refreshes = 0;
    const p = ballotPage("en-US", async () => { refreshes++; });
    if (submitting) {
      p.reply(packet(stage, 1));
      await p.click("Load blind ballot");
      await p.click("Reject");
      await p.click("Review submission");
    }
    const resolve = p.defer();
    const pending = p.click(submitting ? "Confirm submission" : "Load blind ballot");
    p.render();
    if (switchWorkspace) {
      p.session.workspaceId = "B";
      p.render();
      p.session.workspaceId = workspace_id;
      p.render();
    } else p.expire();
    assert.equal(p.wire.at(-1).signal.aborted, true);
    assert.doesNotMatch(p.html(), /Question|Clarity|Submitted/);
    p.reply(packet("RESOLVE", 0));
    await p.click(switchWorkspace ? "Load blind ballot" : "Reload ballot");
    resolve({ status: submitting ? 201 : 200, json: async () => submitting ? { accepted: true } : packet() });
    await pending;
    assert.match(p.html(), /Both reviewers agree/);
    assert.doesNotMatch(p.html(), /Question|Submitted/);
    assert.equal(p.wire.filter(r => r.method === "POST").length, Number(submitting));
    assert.equal(refreshes, 0);
  }
});

test("next unrated skips rated slots, wraps and never submits or exposes identifiers", async () => {
  const p = ballotPage(), batch = packet("REVIEW", 500);
  batch.samples.forEach((s, i) => { s.slot = i.toString(16).padStart(64, "0"); });
  p.reply(batch);
  await p.click("Load blind ballot");
  await p.click("Next");
  await p.click("Reject");
  await p.click("Previous");
  await p.click("Next unrated");
  assert.match(p.html(), /Rated 1 \/ 500.*Question 2</);
  assert.doesNotMatch(p.html(), /[a-f0-9]{64}|PASS|REJECT/);
  assert.equal(p.wire.length, 1);

  const q = ballotPage("zh-CN");
  q.reply(packet("RESOLVE", 3));
  await q.click("领取盲评题组");
  await q.click("下一题");
  await q.click("拒绝");
  await q.click("下一未判题");
  await q.click("通过");
  await q.click("下一未判题");
  assert.match(q.html(), /已判断 2 \/ 3.*Question 0</);
  await q.click("通过");
  assert.ok(q.button("下一未判题").disabled);
  assert.equal(q.wire.length, 1);
});

test("only explicit continuation extends a draft, including during confirmation", async () => {
  const p = ballotPage();
  p.reply(packet("REVIEW", 1));
  await p.click("Load blind ballot");
  p.sleep(12);
  await p.click("Pass");
  assert.equal(p.button("Continue reviewing"), undefined);
  p.fire(1);
  assert.match(p.html(), /role="alert".*within 2 minutes/);
  p.sleep(1);
  await p.click("Review submission");
  await p.click("Continue reviewing");
  assert.ok(p.button("Confirm submission"));
  assert.equal(p.button("Continue reviewing"), undefined);
  p.fire(13);
  assert.ok(p.button("Continue reviewing"));
  await p.click("Go back");
  assert.match(p.html(), /aria-pressed="true">Pass/);
  p.fire(2);
  assert.match(p.html(), /timed out/);
  assert.doesNotMatch(p.html(), /Question|Continue reviewing|Confirm submission/);
  assert.equal(p.wire.length, 1);
});

test("wake checks wall time, stale continuation never revives an expired or closed ballot", async () => {
  for (const action of ["focus", "visibilitychange", "click", "leave", "account", "logout"]) {
    const p = ballotPage("zh-CN");
    p.reply(packet());
    await p.click("领取盲评题组");
    p.sleep(14);
    p.wake("visibilitychange");
    assert.match(p.html(), /2 分钟内清空/);
    const resume = p.button("继续审阅").onClick;
    if (action === "account") p.session.userId = "bob";
    else if (action === "logout") p.session.connected = false;
    else if (action === "leave") p.leave();
    else {
      p.sleep(1);
      if (action !== "click") p.wake(action);
    }
    p.render();
    if (action !== "click") assert.doesNotMatch(p.html(), /Question|继续审阅|Clarity/);
    resume();
    p.render();
    assert.doesNotMatch(p.html(), /Question|继续审阅|Clarity/);
    if (["focus", "visibilitychange", "click"].includes(action)) assert.match(p.html(), /已超时/);
    assert.equal(p.wire.length, 1);
  }
});

test("continuing only extends local reading time and a server conflict still clears the draft", async () => {
  const p = ballotPage("zh-CN");
  p.reply(packet("REVIEW", 1));
  await p.click("领取盲评题组");
  await p.click("拒绝");
  p.fire(13);
  await p.click("继续审阅");
  assert.equal(p.wire.length, 1);
  await p.click("核对提交");
  assert.equal(p.wire.length, 1);
  p.reply({}, 409);
  await p.click("确认提交");
  assert.match(p.html(), /题组已失效/);
  assert.doesNotMatch(p.html(), /Question|继续审阅|确认提交/);
  assert.equal(p.wire.length, 2);
  assert.deepEqual(JSON.parse(p.wire[1].body), { packet_id: id("a"), labels: { [id("0")]: "REJECT" } });
});

test("wall-clock expiry takes precedence over a delayed timer after sleep", async () => {
  for (const action of ["load", "confirm", "receipt", "resolution"]) {
    let refreshes = 0;
    const p = ballotPage("en-US", async () => { refreshes++; });
    if (action !== "load") {
      p.reply(packet(action === "resolution" ? "RESOLVE" : "REVIEW", 1));
      await p.click("Load blind ballot");
      await p.click("Pass");
      await p.click("Review submission");
    }
    if (action === "confirm") {
      p.sleep();
      await p.click("Confirm submission");
      assert.equal(p.wire.length, 1);
    } else {
      const resolve = p.defer();
      const pending = p.click(action === "load" ? "Load blind ballot" : "Confirm submission");
      p.sleep();
      resolve({ status: action === "load" ? 200 : 201, json: async () => action === "load" ? packet() : { accepted: true } });
      await pending;
    }
    assert.match(p.html(), /timed out/);
    assert.equal(refreshes, 0);
    assert.doesNotMatch(p.html(), /Submitted|Clarity|Question/);
  }
});
