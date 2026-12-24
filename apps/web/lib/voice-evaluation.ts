import type { MetricValueView } from "./api/evaluation";

export const windows = ["24", "168", "720"] as const;
export const intents = ["tech", "control", "social"] as const;
export const interviewModes = ["project", "interview", "answer"] as const;
export function interviewMode(value: unknown) {
  return interviewModes.find(mode => mode === value);
}
export const statuses = ["SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN_OUTCOME"] as const;
export const failures = ["protocol", "setup", "upstream", "timeout", "forbidden", "disconnect", "revoked", "cancelled", "internal"] as const;
export const stages = [
  "endpoint_ms", "asr_final_ms", "routing_ms", "foreground_first_token_ms", "foreground_ready_ms",
  "expert_first_token_ms", "first_phrase_ms",
  "tts_begin_ms", "tts_first_audio_ms", "expert_audio_ms",
  "server_audio_ms", "first_sound_ms", "local_silence_ms", "elapsed_ms",
] as const;
export const checks = [
  "recognition_review", "computed_check", "reasoning_requested", "foreground_called", "foreground_used", "introduction",
  "classifier_called", "expert_called", "script_matched", "usage_complete", "fact_pass",
  "fact_corrected", "project_probe_pass", "coaching_relevant", "coaching_repeat",
  "coaching_depth", "coaching_practical", "practice_finished",
] as const;
// Each duration has both p50 and p95. Combined is a server aggregate of paired
// observations. Never add two percentiles or infer a missing endpoint.
export const voiceLatency = [
  "combined", "endpoint", "first_sound", "server_audio", "recognition", "phrase_wait",
  "foreground_first_token", "foreground_ready", "expert_audio", "expert_handoff",
  "speaker_wait", "synthesis", "relay_playout", "local_silence",
] as const;
export const voiceMetricGroups = {
  routing: ["intent_accuracy", "technical_dispatch_rate", "foreground_use_rate", "simple_bypass_rate", "retrieval_hit_rate"],
  quality: [
    "completion_rate", "script_match_rate", "project_probe_rate", "fact_pass_rate",
    "fact_corrected_rate", "technical_pass_rate", "usage_complete_rate", "mean_estimated_cny",
  ],
  coaching: ["coaching_relevant_rate", "coaching_repeat_rate", "coaching_depth_rate", "coaching_practical_rate"],
} as const;
export const initialFilters = {
  hours: "24", agent_version_id: "", intent: "", status: "", interview_mode: "", profile_hash: "",
};

type Intent = typeof intents[number];
type Status = typeof statuses[number];
export type VoiceTurn = {
  turn_id: string;
  created_at: string;
  agent_version_id: string;
  profile_hash: string;
  status: Status;
  estimated_cny: number | null;
  metrics: Partial<Record<typeof stages[number], number> & Record<typeof checks[number], boolean>> & {
    intent?: Intent;
    interview_mode?: typeof interviewModes[number];
    reference_intent?: Intent;
    evidence_count?: number;
    reasoning_tokens?: number;
    foreground_in?: number;
    foreground_out?: number;
    tts_finished?: number;
    tts_started?: number;
    failure_code?: typeof failures[number];
    tts_wait?: "response" | "first_audio" | "more_audio" | "receipt";
  };
};

export const gateReasons = [
  "sample", "coverage", "failure", "latency", "unknown", "uncertain", "accuracy", "route", "transcript", "fidelity",
] as const;
export type VoiceGateReason = typeof gateReasons[number];
export type VoiceGate = "insufficient" | "review" | "within";

// Informational review flags only, independent of publication policy.
type VoiceGroup = {
  agent_version_id: string;
  profile_hash: string;
  total: number;
  gate: VoiceGate;
  reasons: VoiceGateReason[];
};

export type VoiceCohort = VoiceGroup & {
  success: number;
  first_p50_ms: number | null;
  first_p95_ms: number | null;
  failure_rate: number | null;
  first_n: number;
  server_p50_ms: number | null;
  mean_cost_cny: number | null;
};

export type VoiceFidelity = {
  pairs: number;
  errors: number;
  chars: number;
  terms: number;
  term_hits: number;
  number_changed: number;
  negation_changed: number;
};

// The wire order differs from the order in the mode selector.
export const confusionRows = ["answer", "interview", "project"] as const;
export const confusionColumns = [...confusionRows, "missing"] as const;
export type VoiceBenchmark = VoiceGroup & {
  build: string;
  experiment_id: string;
  dataset_hash: string;
  evaluator_hash: string;
  seal_id: string;
  passed: number;
  failed: number;
  uncertain: number;
  errors: number;
  technical_total: number;
  technical_passed: number;
  route_correct: number;
  confusion: number[][];
  asr: VoiceFidelity;
  tts: VoiceFidelity;
};

type Continuity = {
  covered_turns: number;
  sessions: number;
  multi_turn: number;
  with_non_success: number;
  practice: number;
  practice_to_review: number;
  repeat_checked: number;
  repeat_detected: number;
};

export type VoiceReport = {
  continuity?: Continuity;
  generated_at: string;
  hours: number;
  limited: boolean;
  total: number;
  versions: string[];
  profiles?: string[];
  cohorts?: VoiceCohort[];
  benchmarks?: VoiceBenchmark[];
  statuses: Record<string, number>;
  intents: Record<string, number>;
  metrics: Record<string, MetricValueView>;
  turns: VoiceTurn[];
};

export type VoiceFilters = Omit<typeof initialFilters, "interview_mode" | "profile_hash"> & {
  interview_mode?: string;
  profile_hash?: string;
};

export function isVoiceHash(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(value);
}

export function voicePath(workspaceId: string, filters: VoiceFilters) {
  const { hours, agent_version_id, intent, status, interview_mode = "", profile_hash = "" } = filters;
  if (!windows.some(v => v === hours)
    || (intent && !intents.some(v => v === intent))
    || (status && !statuses.some(v => v === status))
    || (interview_mode !== "" && !interviewMode(interview_mode))
    || (profile_hash !== "" && !isVoiceHash(profile_hash))
    || (agent_version_id && !isUuid(agent_version_id))) {
    throw new Error("Invalid voice filters");
  }
  const query = new URLSearchParams({ hours });
  if (agent_version_id) query.set("agent_version_id", agent_version_id);
  if (intent) query.set("intent", intent);
  if (status) query.set("status", status);
  if (interview_mode) query.set("interview_mode", interview_mode);
  if (profile_hash) query.set("profile_hash", profile_hash);
  return `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/evaluations/voice?${query}`;
}

const count = (n: number) => Number.isSafeInteger(n) && n >= 0;
const observation = (n: number | null) => n === null || (Number.isFinite(n) && n >= 0);

function validGroup(row: VoiceGroup) {
  return row != null && isUuid(row.agent_version_id) && isVoiceHash(row.profile_hash)
    && count(row.total) && ["insufficient", "review", "within"].includes(row.gate)
    && Array.isArray(row.reasons) && row.reasons.every(reason => gateReasons.includes(reason));
}

function validCohort(row: VoiceCohort) {
  return validGroup(row) && count(row.success) && count(row.first_n)
    && [row.first_p50_ms, row.first_p95_ms, row.server_p50_ms, row.mean_cost_cny,
      row.failure_rate].every(observation)
    && (row.failure_rate === null || row.failure_rate <= 1);
}

function validFidelity(data: VoiceFidelity) {
  return data != null && [data.pairs, data.errors, data.chars, data.terms, data.term_hits,
    data.number_changed, data.negation_changed].every(count);
}

function validBenchmark(row: VoiceBenchmark) {
  return validGroup(row) && isUuid(row.experiment_id)
    && typeof row.build === "string" && /^[0-9a-f]{40}$/.test(row.build)
    && [row.dataset_hash, row.evaluator_hash, row.seal_id].every(isVoiceHash)
    && [row.passed, row.failed, row.uncertain, row.errors, row.technical_total,
      row.technical_passed, row.route_correct].every(count)
    && validFidelity(row.asr) && validFidelity(row.tts)
    && Array.isArray(row.confusion) && row.confusion.length === confusionRows.length
    && row.confusion.every(line => Array.isArray(line)
      && line.length === confusionColumns.length && line.every(count));
}

// Check only the optional extensions. The server owns filtering, denominators and review decisions.
function checkExtensions({ profiles, cohorts, benchmarks, continuity: c, total }: VoiceReport) {
  if ((c !== undefined && (!c || ![c.covered_turns, c.sessions, c.multi_turn, c.with_non_success,
      c.practice, c.practice_to_review, c.repeat_checked, c.repeat_detected].every(count)
      || c.covered_turns > total || c.sessions + c.multi_turn > c.covered_turns
      || Math.max(c.multi_turn, c.with_non_success, c.practice, c.repeat_checked) > c.sessions
      || c.practice_to_review > Math.min(c.multi_turn, c.practice) || c.repeat_detected > c.repeat_checked))
    || (profiles !== undefined && !(Array.isArray(profiles) && profiles.every(isVoiceHash)))
    || (cohorts !== undefined && !(Array.isArray(cohorts) && cohorts.length <= 12 && cohorts.every(validCohort)))
    || (benchmarks !== undefined && !(Array.isArray(benchmarks) && benchmarks.every(validBenchmark)))) {
    throw new Error("Invalid voice report");
  }
}

export function measured(metric?: MetricValueView): number | null {
  if (!metric || metric.status !== "AVAILABLE" || !(metric.sample_count > 0)) return null;
  const raw = metric.value;
  if (typeof raw !== "number" && (typeof raw !== "string" || !raw.trim())) return null;
  const value = Number(raw);
  return Number.isFinite(value) && value >= 0 ? value : null;
}

// A cancelled request can still resolve if token renewal or body parsing was in flight.
export async function loadVoiceReport(
  request: (path: string, signal: AbortSignal) => Promise<VoiceReport>,
  workspace: string,
  filters: VoiceFilters,
  signal: AbortSignal,
): Promise<VoiceReport | undefined> {
  if (signal.aborted) return;
  try {
    const data = await request(voicePath(workspace, filters), signal);
    if (signal.aborted) return;
    checkExtensions(data);
    return data;
  } catch (error) {
    if (!signal.aborted) throw error;
  }
}

export function voiceFormat(locale: string) {
  const numeric = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const currency = new Intl.NumberFormat(locale, { style: "currency", currency: "CNY", maximumFractionDigits: 6 });
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 });
  return {
    ms: (n?: number | null) => n != null && Number.isFinite(n) ? numeric.format(n) + " ms" : "—",
    rate: (n?: number | null) => n != null && Number.isFinite(n) ? percent.format(n) : "—",
    cost: (n: number | null) => n != null && Number.isFinite(n) ? currency.format(n) : "—",
  };
}
