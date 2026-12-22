import assert from "node:assert/strict";
import test from "node:test";
import type { MetricValueView } from "./api/evaluation.ts";
import {
  checks, initialFilters, intents, interviewMode, loadVoiceReport, measured, statuses, voiceFormat, voicePath, windows,
  type VoiceReport, type VoiceTurn,
} from "./voice-evaluation.ts";

const version = "29754e6a-72d4-44ce-afb1-b4f81ee7c5e0";
const observed: MetricValueView = {
  name: "voice_fact_pass_rate", status: "AVAILABLE", value: 0, sample_count: 1, numerator: 0,
  denominator: 1, reason: null, evaluator_version: "voice-online-v1", details: { eligible: 4 },
};

test("plural workspace route defaults to 24 hours and only serializes allowlisted keys", () => {
  const input = { ...initialFilters, subject: "other", accessToken: "private", transcript: "text" };
  assert.equal(voicePath("a/b", input), "/api/v1/workspaces/a%2Fb/evaluations/voice?hours=24");
});

test("all allowed combinations use the exact filter contract", () => {
  for (const hours of windows) for (const intent of intents) for (const status of statuses) {
    const path = voicePath("w", { hours, intent, status, agent_version_id: version });
    assert.equal(path, `/api/v1/workspaces/w/evaluations/voice?hours=${hours}&agent_version_id=${version}&intent=${intent}&status=${status}`);
  }
});

test("mode filters combine with intent and reject unrecognized values", () => {
  for (const mode of ["project", "interview", "answer"]) {
    assert.equal(interviewMode(mode), mode);
    assert.equal(voicePath("w", { ...initialFilters, intent: "tech", interview_mode: mode }),
      `/api/v1/workspaces/w/evaluations/voice?hours=24&intent=tech&interview_mode=${mode}`);
  }
  for (const mode of ["tech", "PROJECT", "answer&hours=720", " project"]) {
    assert.equal(interviewMode(mode), undefined);
    assert.throws(() => voicePath("w", { ...initialFilters, interview_mode: mode }));
  }
});

test("legacy turns have no inferred mode or project grade; observed failures count", () => {
  const legacy: VoiceTurn["metrics"] = { intent: "tech", fact_pass: true };
  assert.equal(interviewMode(legacy.interview_mode), undefined);
  assert.equal(legacy.project_probe_pass, undefined);
  assert.ok(checks.includes("project_probe_pass"));
  const probe = { ...observed, name: "voice_project_probe_rate" };
  assert.equal(measured({ ...probe, status: "NOT_APPLICABLE", sample_count: 0 }), null);
  assert.equal(measured(probe), 0);
});

test("invalid query values fail closed", () => {
  for (const invalid of [{ hours: "1" }, { status: "FAIL" }, { intent: "tech&status=FAILED" }, { agent_version_id: "bad" }]) {
    assert.throws(() => voicePath("w", { ...initialFilters, ...invalid }));
  }
});

test("missing grades, empty cohorts and incomplete pricing never render as zero", () => {
  assert.equal(measured(), null);
  for (const override of [
    { status: "NOT_APPLICABLE", reason: "independent_listening_required" },
    { status: "NOT_AVAILABLE", reason: "insufficient_voice_evidence" },
    { value: null }, { value: "" }, { value: "NaN" }, { sample_count: 0 },
  ]) assert.equal(measured({ ...observed, ...override }), null);
});

test("measured zero and server-supplied rates remain distinct from missing evidence", () => {
  assert.equal(measured(observed), 0);
  assert.equal(measured({ ...observed, value: "0.75" }), .75);
  for (const locale of ["en-US", "zh-CN"]) {
    const fmt = voiceFormat(locale);
    assert.equal(fmt.rate(0), "0%");
    assert.equal(fmt.ms(0), "0 ms");
    assert.equal(fmt.ms(undefined), "—");
    assert.equal(fmt.cost(null), "—");
    assert.match(fmt.cost(.00128), /0\.00128/);
  }
});

test("a late response after workspace change is discarded even if transport ignores cancellation", async () => {
  const previous = new AbortController();
  const mock: VoiceReport = {
    generated_at: "2026-12-22T08:00:00Z", hours: 24, limited: true, total: 1,
    versions: [version], statuses: { SUCCEEDED: 1 }, intents: { tech: 1 },
    metrics: { voice_fact_pass_rate: observed }, turns: [],
  };
  const pending = loadVoiceReport(async (_, signal) => {
    assert.equal(signal, previous.signal);
    return mock;
  }, "old", initialFilters, previous.signal);
  previous.abort();
  assert.equal(await pending, undefined);
  assert.equal(await loadVoiceReport(async () => assert.fail(), "old", initialFilters, previous.signal), undefined);
  const current = await loadVoiceReport(async (path) => {
    assert.match(path, /workspaces\/new\//);
    return { ...mock, versions: [], metrics: {}, total: 0 };
  }, "new", initialFilters, new AbortController().signal);
  assert.deepEqual(current?.versions, []);
  assert.deepEqual(current?.metrics, {});
});
