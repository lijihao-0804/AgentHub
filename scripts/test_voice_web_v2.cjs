// Offline only. Compile with the web project's TypeScript, without a dev server or disk output.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const { test } = require("node:test");

const web = path.resolve(__dirname, "../apps/web");
const ts = createRequire(path.join(web, "package.json"))("typescript");
const filenames = ["lib/voice-evaluation.ts", "i18n/locales/en-US.ts", "i18n/locales/zh-CN.ts"];

function readModule(filename) {
  const source = fs.readFileSync(path.join(web, filename), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  // These three files have only type imports and need no browser globals.
  new Function("exports", js)(exports);
  return exports;
}

const voice = readModule(filenames[0]);
const messages = [
  readModule(filenames[1]).enUS.evaluation.voice,
  readModule(filenames[2]).zhCN.evaluation.voice,
];
const version = "29754e6a-72d4-44ce-afb1-b4f81ee7c5e0";
const hash = "0123456789abcdef".repeat(4);
const oldFilters = { hours: "24", agent_version_id: "", status: "", intent: "" };
const legacy = {
  generated_at: "2026-12-22T08:00:00Z", hours: 24, limited: false, total: 0,
  versions: [], statuses: {}, intents: {}, metrics: {}, turns: [],
};
const group = {
  agent_version_id: version, profile_hash: hash, total: 1, gate: "insufficient", reasons: ["sample"],
};
const cohort = {
  ...group, success: 1, first_p50_ms: null, first_p95_ms: null, failure_rate: 0, first_n: 0,
  server_p50_ms: 287, mean_cost_cny: null,
};
const counts = {
  pairs: 0, errors: 0, chars: 0, terms: 0, term_hits: 0, number_changed: 0, negation_changed: 0,
};
const benchmark = {
  ...group, build: "a".repeat(40), experiment_id: version, dataset_hash: hash, evaluator_hash: hash,
  seal_id: hash, passed: 0, failed: 0, uncertain: 0, errors: 1, technical_total: 1,
  technical_passed: 0, route_correct: 0, confusion: [[0, 0, 0, 1], [0, 0, 0, 0], [0, 0, 0, 0]],
  asr: counts, tts: counts,
};

test("old clients omit the profile and combined filters serialize only allowed keys", () => {
  const base = "/api/v1/workspaces/a%2Fb/evaluations/voice?hours=24";
  for (const filters of [oldFilters, voice.initialFilters]) {
    assert.equal(voice.voicePath("a/b", filters), base);
  }
  assert.equal(voice.initialFilters.profile_hash, "");
  const filters = {
    ...oldFilters, profile_hash: hash, agent_version_id: version, interview_mode: "interview",
    status: "SUCCEEDED", intent: "tech", material: "omit", subject: "omit",
  };
  assert.equal(voice.voicePath("a/b", filters), base +
    `&agent_version_id=${version}&intent=tech&status=SUCCEEDED&interview_mode=interview&profile_hash=${hash}`);
});

test("only 64 lowercase hex characters pass, without coercion or trimming", async () => {
  assert.equal(voice.isVoiceHash(hash), true);
  for (const value of [hash.slice(1), hash + "0", hash.toUpperCase(), hash + "\n", " " + hash,
    "Ｇ".repeat(64), "g".repeat(64), hash + "&hours=168", null, [hash], false, 0, {}]) {
    assert.equal(voice.isVoiceHash(value), false);
    let sent = false;
    await assert.rejects(voice.loadVoiceReport(async () => { sent = true; }, "w",
      { ...oldFilters, profile_hash: value }, new AbortController().signal), /Invalid voice filters/);
    assert.equal(sent, false);
  }
});

test("online and independent evidence stay separate even when no online turns exist", async () => {
  const report = { ...legacy, profiles: [hash], cohorts: [], benchmarks: [benchmark] };
  for (const payload of [legacy, report]) {
    const result = await voice.loadVoiceReport(async () => payload, "w", oldFilters,
      new AbortController().signal);
    assert.deepEqual(result, payload);
    assert.equal(result.total, 0);
    assert.deepEqual(result.metrics, {});
  }
  assert.deepEqual(voice.confusionRows, ["answer", "interview", "project"]);
  assert.deepEqual(voice.confusionColumns, [...voice.confusionRows, "missing"]);
  assert.equal(benchmark.confusion[voice.confusionRows.indexOf("answer")][3], 1);
});

test("workspace changes discard stale profiles, benchmarks and failures", async () => {
  for (const failed of [false, true]) {
    const old = new AbortController();
    const pending = voice.loadVoiceReport(async () => {
      await Promise.resolve();
      if (failed) throw new Error("stale");
      return { ...legacy, profiles: [hash], cohorts: [cohort], benchmarks: [benchmark] };
    }, "old", { ...oldFilters, profile_hash: hash }, old.signal);
    old.abort();
    assert.equal(await pending, undefined);
  }
  await assert.rejects(voice.loadVoiceReport(async () => { throw new Error("current"); },
    "new", voice.initialFilters, new AbortController().signal), /current/);
});

test("malformed optional sections cannot be shown as validated observations", async () => {
  const load = extra => voice.loadVoiceReport(async () => ({ ...legacy, ...extra }),
    "w", oldFilters, new AbortController().signal);
  assert.equal((await load({ cohorts: [cohort] })).cohorts[0].first_n, 0);
  for (const bad of [
    { profiles: [hash.toUpperCase()] }, { profiles: null }, { cohorts: Array(13).fill(cohort) },
    ...[{ agent_version_id: "bad" }, { success: true }, { first_n: -1 }, { mean_cost_cny: "0" },
      { gate: "release" }, { reasons: ["approved"] }].map(change => ({ cohorts: [{ ...cohort, ...change }] })),
    ...[{ experiment_id: "bad" }, { build: hash }, { dataset_hash: "bad" }, { seal_id: "BAD" },
      { evaluator_hash: hash.toUpperCase() }, { technical_passed: 1.2 },
      { tts: { ...counts, pairs: -1 } }, { asr: { ...counts, terms: null } },
      { confusion: [[0, 1, 2, 3]] }, { confusion: Array(3).fill([0, 1, 2]) },
      { confusion: Array(3).fill([0, 0, false, 1]) },
    ].map(change => ({ benchmarks: [{ ...benchmark, ...change }] })),
  ]) await assert.rejects(load(bad), /Invalid voice report/);
});

test("metric mappings and localized labels include every new observation", () => {
  assert.deepEqual(voice.gateReasons, ["sample", "coverage", "failure", "latency", "unknown",
    "uncertain", "accuracy", "route", "transcript", "fidelity"]);
  const rates = Object.values(voice.voiceMetricGroups).flat();
  for (const stage of ["endpoint", "combined", "local_silence", "expert_handoff"]) {
    assert.ok(voice.voiceLatency.includes(stage));
  }
  assert.ok(voice.stages.includes("endpoint_ms"));
  for (const flag of ["coaching_relevant", "coaching_repeat", "coaching_depth", "coaching_practical",
    "fact_corrected", "usage_complete"]) {
    assert.ok(voice.checks.includes(flag));
    assert.ok(rates.includes(flag + "_rate"));
  }
  for (const labels of messages) {
    for (const key of [...voice.stages, ...voice.checks, ...rates, ...Object.keys(voice.voiceMetricGroups),
      ...voice.voiceLatency.map(k => k + "_ms"), "profiles", "cohorts", "benchmarks"]) {
      assert.ok(labels[key]?.trim(), key);
    }
    assert.deepEqual(Object.keys(labels.reason).sort(), [...voice.gateReasons].sort());
    for (const key of ["insufficient", "review", "within"]) assert.ok(labels.gate[key]);
  }
});

test("zero and missing samples remain distinct", () => {
  const fmt = voice.voiceFormat("zh-CN");
  assert.equal(fmt.rate(cohort.failure_rate), "0%");
  assert.equal(fmt.rate(null), "—");
  assert.equal(fmt.ms(cohort.first_p95_ms), "—");
  assert.equal(fmt.cost(cohort.mean_cost_cny), "—");
  const metric = { status: "AVAILABLE", sample_count: 1, value: 0 };
  assert.equal(voice.measured(metric), 0);
  for (const value of [null, " ", [], false, Infinity, -1]) {
    assert.equal(voice.measured({ ...metric, value }), null);
  }
  assert.equal(voice.measured({ ...metric, sample_count: 0 }), null);
});

test("TypeScript checks both report generations and the two locale schemas in memory", () => {
  const options = {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, strict: true,
    moduleResolution: ts.ModuleResolutionKind.Bundler, noEmit: true, skipLibCheck: true,
    baseUrl: web, paths: { "@/*": ["./*"] }, typeRoots: [path.join(web, "node_modules/@types")],
  };
  const filename = path.join(web, "lib/voice-offline-check.ts").replaceAll("\\", "/");
  const source = `
    import { voicePath, type VoiceBenchmark, type VoiceCohort, type VoiceReport } from "./voice-evaluation";
    voicePath("w", ${JSON.stringify(oldFilters)});
    const oldReport: VoiceReport = ${JSON.stringify(legacy)};
    const cohort: VoiceCohort = ${JSON.stringify(cohort)};
    const benchmark: VoiceBenchmark = ${JSON.stringify(benchmark)};
    const current: VoiceReport = { ...oldReport, profiles: [], cohorts: [cohort], benchmarks: [benchmark] };
    // @ts-expect-error advisory gates cannot authorize a release
    cohort.gate = "publish";
    // @ts-expect-error unknown gate reasons
    benchmark.reasons = ["approved"];
  `;
  const host = ts.createCompilerHost(options);
  const read = host.readFile.bind(host);
  host.readFile = file => file.replaceAll("\\", "/") === filename ? source : read(file);
  const program = ts.createProgram([filename, ...filenames.map(f => path.join(web, f))], options, host);
  const errors = ts.getPreEmitDiagnostics(program);
  assert.equal(errors.length, 0, ts.formatDiagnostics(errors, host));
});
