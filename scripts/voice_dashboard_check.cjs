#!/usr/bin/env node
"use strict";

// node scripts/voice_dashboard_check.cjs --port 3122
// --self-check validates Chrome and the synthetic reports without contacting Next.
// No account files, persistent browser profiles, API server or model are used.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { parseArgs } = require("node:util");
const root = path.resolve(__dirname, "..");
const api = "/api/v1";
const voice = "/evaluations/voice";
const sum = values => values.reduce((a, b) => a + b, 0);
const uuid = digit => digit.repeat(8) + "-1234-4567-8abc-" + digit.repeat(12);
const organization = { id: uuid("9"), name: "语音试验室" };
const spaces = ["对照工作区", "隔离工作区"].map((name, i) => ({
  id: uuid(String(i + 1)), organization_id: organization.id, name,
  workspace_role: "VIEWER", permissions: ["workspace_read"],
}));
const endpoint = space => api + "/workspaces/" + space.id + voice;

// Same npm cache fallback as frontend_product_qa.cjs, without its account bootstrap.
function playwright() {
  if (process.env.PLAYWRIGHT_MODULE_PATH) return require(process.env.PLAYWRIGHT_MODULE_PATH);
  const cache = path.join(process.env.LOCALAPPDATA || "", "npm-cache", "_npx");
  const paths = [path.join(root, "apps/web"), root];
  if (fs.existsSync(cache)) {
    paths.push(...fs.readdirSync(cache).map(dir => path.join(cache, dir))
      .filter(dir => fs.existsSync(path.join(dir, "node_modules/playwright/package.json")))
      .sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs));
  }
  return require(require.resolve("playwright", { paths }));
}

function cohort(id, total, success, first, tail, server, cost, gate, reasons) {
  return {
    agent_version_id: uuid(id), profile_hash: (id + "0").repeat(32),
    total, success, first_n: first === null ? 0 : success,
    first_p50_ms: first, first_p95_ms: tail, server_p50_ms: server,
    mean_cost_cny: cost, failure_rate: (total - success) / total, gate, reasons,
  };
}
const a = cohort("a", 40, 40, 723, 943, 589, 0.012, "within", []);
const b = cohort("b", 32, 28, 852, 1605, 675, 0.016, "review", ["failure", "latency"]);
const c = cohort("c", 5, 5, null, null, 497, null, "insufficient", ["sample", "coverage"]);
const benchmark = {
  agent_version_id: a.agent_version_id, profile_hash: a.profile_hash,
  experiment_id: uuid("d"), build: "38".repeat(20), dataset_hash: "47".repeat(32),
  evaluator_hash: "56".repeat(32), seal_id: "65".repeat(32),
  total: 24, passed: 19, failed: 2, uncertain: 2, errors: 1,
  technical_total: 10, technical_passed: 8, route_correct: 21,
  confusion: [[9, 1, 0, 0], [0, 6, 1, 0], [0, 0, 6, 1]],
  asr: { pairs: 23, errors: 17, chars: 923, terms: 51, term_hits: 48, number_changed: 1, negation_changed: 0 },
  tts: { pairs: 22, errors: 13, chars: 987, terms: 43, term_hits: 41, number_changed: 0, negation_changed: 1 },
  gate: "review", reasons: ["uncertain", "accuracy", "fidelity"],
};

function metrics(group, total, success) {
  const output = {};
  function add(key, value, n, eligible, reason = null) {
    const name = "voice_" + key;
    const rate = key.endsWith("_rate") && n > 0;
    output[name] = {
      name, value, sample_count: n, details: { eligible }, evaluator_version: "fixture-v1",
      numerator: rate ? Math.round(value * n) : null, denominator: rate ? n : null,
      status: reason ? "NOT_APPLICABLE" : n ? "AVAILABLE" : "NOT_AVAILABLE",
      reason: reason || (n ? null : "insufficient_voice_evidence"),
    };
  }
  const complete = group !== c;
  const first = group ? group.first_p50_ms : 789;
  const times = {
    first_sound: [first, group ? group.first_p95_ms : 1349],
    server_audio: [group ? group.server_p50_ms : 641, 896],
    recognition: [112, 175], phrase_wait: [254, 536], speaker_wait: [0, 18],
    synthesis: [246, 389], relay_playout: [135, 428],
    endpoint: [213, 331], combined: complete ? [981, 1576] : [null, null],
    local_silence: complete ? [41, 87] : [null, null],
  };
  for (const [key, pair] of Object.entries(times)) {
    const eligible = key === "local_silence" ? 2 : success;
    pair.forEach((value, i) => add(key + (i ? "_p95_ms" : "_p50_ms"),
      value, value === null ? 0 : eligible, eligible));
  }
  add("completion_rate", success / total, total, total);
  add("usage_complete_rate", complete ? 1 : 0, total, total);
  add("technical_pass_rate", null, 0, success, "independent_listening_required");
  add("mean_estimated_cny", group ? group.mean_cost_cny : 0.013778, complete ? total : 0, total);
  for (const [name, hits] of Object.entries({
    intent_accuracy: 4, technical_dispatch_rate: 4, simple_bypass_rate: 4, retrieval_hit_rate: 2,
    script_match_rate: 4, project_probe_rate: 3, fact_pass_rate: 3, fact_corrected_rate: 1,
    coaching_relevant_rate: 3, coaching_repeat_rate: 1, coaching_depth_rate: 2, coaching_practical_rate: 3,
  })) add(name, hits / 4, 4, 4);
  return output;
}

function report(space, query) {
  const version = query.get("agent_version_id");
  const profile = query.get("profile_hash");
  const available = space === spaces[0] ? [a, b] : [c];
  const versions = available.map(g => g.agent_version_id);
  const groups = available.filter(g => !version || g.agent_version_id === version);
  const profiles = groups.map(g => g.profile_hash);
  const cohorts = groups.filter(g => !profile || profile === g.profile_hash);
  const total = sum(cohorts.map(g => g.total));
  const success = sum(cohorts.map(g => g.success));
  const now = new Date().toISOString();
  return {
    generated_at: now, hours: Number(query.get("hours") || 24), limited: false,
    total, versions, profiles, cohorts, benchmarks: cohorts.includes(a) ? [benchmark] : [],
    statuses: { SUCCEEDED: success, FAILED: total - success }, intents: { tech: total },
    metrics: total ? metrics(cohorts.length === 1 ? cohorts[0] : null, total, success) : {},
    turns: cohorts.map(g => ({
      turn_id: uuid(String([a, b, c].indexOf(g) + 4)), created_at: now,
      agent_version_id: g.agent_version_id, profile_hash: g.profile_hash, status: "SUCCEEDED",
      estimated_cny: g.mean_cost_cny,
      metrics: {
        intent: "tech", interview_mode: "project", reference_intent: "tech", evidence_count: 1,
        expert_called: true, classifier_called: false, script_matched: true, project_probe_pass: true,
        usage_complete: g !== c, endpoint_ms: 213, server_audio_ms: g.server_p50_ms,
        ...(g.first_n ? { first_sound_ms: g.first_p50_ms } : {}),
      },
    })),
  };
}

function checkFixtures() {
  const rows = benchmark.confusion;
  assert.deepEqual(rows.map(row => row.length), [4, 4, 4]);
  assert.equal(sum(rows.flat()), benchmark.total);
  assert.equal(sum(rows.map((row, i) => row[i])), benchmark.route_correct);
  assert.equal(benchmark.passed + benchmark.failed + benchmark.uncertain + benchmark.errors, benchmark.total);
  const filtered = report(spaces[0], new URLSearchParams({ profile_hash: b.profile_hash }));
  assert.deepEqual(filtered.profiles, [a.profile_hash, b.profile_hash]);
  assert.deepEqual(filtered.cohorts, [b]);
  assert.equal(filtered.benchmarks.length, 0);
}

async function isolate(context, origin, calls, errors) {
  // Only the selected loopback Next instance is allowed through. Intercept even
  // absolute API URLs so a local build cannot accidentally contact its backend.
  await context.routeWebSocket("**/*", socket => {
    const url = new URL(socket.url());
    if (url.host === new URL(origin).host && url.pathname.startsWith("/_next/")) socket.connectToServer();
    else socket.close();
  });
  await context.route("**/*", route => {
    const req = route.request();
    const { pathname, searchParams, origin: host } = new URL(req.url());
    if (!pathname.startsWith("/api/")) {
      return host === origin && req.method() === "GET" ? route.continue() : route.abort();
    }
    const headers = {
      "access-control-allow-origin": origin, "access-control-allow-credentials": "true",
      "access-control-allow-methods": "GET, POST, OPTIONS",
      "access-control-allow-headers": "authorization, content-type",
    };
    if (req.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    let json;
    if (pathname === api + "/auth/refresh" && req.method() === "POST") {
      json = { user_id: uuid("8"), access_token: "synthetic-local-session", expires_in: 3600 };
    } else if (req.method() !== "GET") {
      errors.push("unexpected API write");
      return route.abort();
    } else if (pathname === api + "/organizations") json = { items: [organization] };
    else if (pathname === api + "/workspaces") json = { items: spaces };
    else {
      const space = spaces.find(s => pathname === endpoint(s));
      if (space) {
        calls.push({ space, query: Object.fromEntries(searchParams) });
        json = report(space, searchParams);
      } else {
        json = spaces.find(s => pathname === api + "/workspaces/" + s.id) ?? { items: [] };
      }
    }
    return route.fulfill({ headers, json });
  });

  await context.addInitScript(({ workspace, source }) => {
    localStorage.setItem("agenthub.workspaceId", workspace);
    localStorage.setItem("agenthub.locale", "zh-CN");
    // Delay completion *after* the old response has arrived. AbortController
    // alone cannot discard a value already in the JSON parsing continuation.
    const read = Response.prototype.json;
    Response.prototype.json = async function () {
      const json = await read.call(this);
      if (window.holdVoice && new URL(this.url).pathname === source) {
        window.holdVoice = false;
        await new Promise(resolve => { window.releaseVoice = resolve; });
        window.voiceReleased = true;
      }
      return json;
    };
  }, { workspace: spaces[0].id, source: endpoint(spaces[0]) });
}

async function inspect(page, out, label) {
  const width = page.viewportSize().width;
  const layout = await page.evaluate(async () => {
    await document.fonts.ready;
    // Opening a disclosure scrolls the page. A full-page capture keeps sticky
    // controls at that offset unless the window and nested scrollports agree.
    const content = document.querySelector(".operations-evaluations");
    const scrollers = Array.from(content.querySelectorAll("*")).filter(el => el.scrollTop || el.scrollLeft);
    for (let el = content; el; el = el.parentElement) scrollers.push(el);
    const start = { top: 0, left: 0, behavior: "instant" };
    for (const el of scrollers) el.scrollTo(start);
    window.scrollTo(start);
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    if (window.scrollY || scrollers.some(el => el.scrollTop)) throw new Error("Scroll position did not reset");
    const topbar = document.querySelector(".topbar");
    if (topbar && topbar.getBoundingClientRect().top > 48) throw new Error("Top bar is not at page start");
    const nodes = [document.documentElement, document.body,
      ...document.querySelectorAll("main, .app-content, .operations-evaluations, .operations-evaluations .panel")];
    return nodes.filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1)
      .map(el => [el.tagName, el.className, el.clientWidth, el.scrollWidth]);
  });
  await page.screenshot({ path: path.join(out, label + "-" + width + ".png"),
    fullPage: true, animations: "disabled" });
  assert.deepEqual(layout, [], label + " horizontal overflow at " + width + ": " + JSON.stringify(layout));
}

async function exercise(browser, origin, out, width) {
  const context = await browser.newContext({
    viewport: { width, height: width === 390 ? 844 : 900 }, locale: "zh-CN",
    serviceWorkers: "block", reducedMotion: "reduce", hasTouch: width === 390,
  });
  const errors = [], calls = [];
  await isolate(context, origin, calls, errors);
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  page.on("pageerror", e => errors.push(e.name));
  const main = page.locator(".operations-evaluations");
  const button = name => main.getByRole("button", { name });
  const group = row => button(new RegExp(row.agent_version_id + " / " + row.profile_hash));
  const profile = main.getByRole("combobox", { name: "语音配置" });
  const checkTotal = n => button(new RegExp("^在线轮次\\s*" + n + "$")).waitFor();
  const selectProfile = async row => {
    await profile.click();
    await page.getByRole("option", { name: row.profile_hash, exact: true }).click();
  };
  let stage = "initial";
  try {
    const response = await page.goto(origin + voice, { waitUntil: "domcontentloaded", timeout: 60000 });
    assert.equal(response.status(), 200, "Next document HTTP status");
    await checkTotal(72);
    await group(a).waitFor();
    await group(b).waitFor();
    for (const [stage, latency] of [["phrase_wait", "254 ms"], ["relay_playout", "428 ms"]]) {
      assert.ok((await main.locator('[data-stage="' + stage + '"]').innerText()).includes(latency));
    }
    const online = await main.innerText();
    for (const s of ["在参考范围内", "建议复核", "981 ms", "87 ms", "用量记录完整率",
      "事实纠正率", "主题相关追问占比", "重复提问占比", "待独立回听"]) {
      assert.ok(online.includes(s), "missing online signal " + s);
    }
    await inspect(page, out, "online");

    stage = "blind";
    await button(/^独立盲听\s*1$/).click();
    const matrix = main.getByRole("table", { name: "意图混淆矩阵" });
    const fidelity = main.getByRole("table", { name: "识别与合成回听" });
    await matrix.waitFor();
    assert.deepEqual(await matrix.locator("thead th").allTextContents(),
      ["真实 / 预测", "知识问答", "模拟面试", "项目深挖", "缺失"]);
    assert.deepEqual(await matrix.locator("tbody th").allTextContents(), ["知识问答", "模拟面试", "项目深挖"]);
    assert.deepEqual(await matrix.locator("td").allTextContents(), benchmark.confusion.flat().map(String));
    assert.deepEqual(await fidelity.locator("td").allTextContents(),
      ["23", "22", "17 / 923", "13 / 987", "48 / 51", "41 / 43", "1", "0", "0", "1"]);
    assert.equal(await group(a).count(), 0);
    await main.getByText("查看实验来源与封存标识", { exact: true }).click();
    for (const key of ["experiment_id", "build", "dataset_hash", "evaluator_hash", "seal_id"]) {
      await main.getByText(benchmark[key], { exact: true }).waitFor();
    }
    await inspect(page, out, "blind");
    await button(/^在线轮次/).click();

    stage = "filters";
    await selectProfile(b);
    await checkTotal(32);
    assert.deepEqual(calls.at(-1).query, { hours: "24", profile_hash: b.profile_hash });
    assert.equal(await group(a).count(), 0);
    await button(/^独立盲听\s*0$/).waitFor();
    await selectProfile(a);
    await checkTotal(40);
    await group(a).click();
    await checkTotal(40);
    assert.deepEqual(calls.at(-1).query,
      { hours: "24", agent_version_id: a.agent_version_id, profile_hash: a.profile_hash });
    await main.locator("details summary").last().click();
    await main.getByText(a.profile_hash, { exact: true }).last().waitFor();
    await inspect(page, out, "filtered");
    await button("重置筛选").click();
    await checkTotal(72);

    stage = "stale workspace";
    await page.evaluate(() => { window.holdVoice = true; });
    await selectProfile(b);
    await page.waitForFunction(() => typeof window.releaseVoice === "function");
    await page.locator(".ws-selector-trigger").click();
    await page.getByRole("menuitem", { name: spaces[1].name }).click();
    await checkTotal(5);
    await group(c).waitFor();
    assert.equal(calls.at(-1).space, spaces[1]);
    assert.deepEqual(calls.at(-1).query, { hours: "24" });
    await page.evaluate(() => window.releaseVoice());
    await page.waitForFunction(() => window.voiceReleased);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await checkTotal(5);
    await button(/^独立盲听\s*0$/).waitFor();
    await group(c).waitFor();
    assert.equal(await group(b).count(), 0);
    await profile.click();
    const options = await main.getByRole("option").allTextContents();
    assert.equal(options.length, 2, "old workspace profiles persisted");
    assert.equal(options[1], c.profile_hash);
    await page.keyboard.press("Escape");
    await inspect(page, out, "isolated");
    assert.deepEqual(errors, []);
    console.log("PASS", width, "online, blind, filters, stale response discarded,", calls.length, "mock reports");
  } catch (error) {
    console.error("FAIL", width, stage, "mock reports", calls.length, "page errors", errors);
    throw error;
  } finally {
    await context.close();
  }
}

async function run() {
  const { values } = parseArgs({ options: { port: { type: "string" }, "self-check": { type: "boolean" } } });
  if (!values["self-check"]) {
    assert.ok(/^\d{1,5}$/.test(values.port) && +values.port > 0 && +values.port <= 65535,
      "Pass --port <running loopback Next port> or --self-check");
  }
  checkFixtures();
  const browser = await playwright().chromium.launch({ channel: "chrome", headless: true });
  try {
    if (values["self-check"]) {
      console.log("PASS synthetic fixtures and Chrome", browser.version());
      return;
    }
    const dir = path.join(root, "output/playwright");
    fs.mkdirSync(dir, { recursive: true });
    const out = fs.mkdtempSync(path.join(dir, "voice-dashboard-"));
    console.log(out);
    for (const width of [1280, 390]) await exercise(browser, "http://127.0.0.1:" + values.port, out, width);
  } finally {
    await browser.close();
  }
}

run().catch(error => {
  // Never dump requests, headers, storage, page text or Next error bodies.
  console.error(error.name, error.message.split("\n")[0]);
  process.exitCode = 1;
});
