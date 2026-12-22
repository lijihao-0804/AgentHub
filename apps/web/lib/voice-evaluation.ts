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
  "asr_final_ms", "routing_ms", "expert_first_token_ms", "tts_first_audio_ms",
  "server_audio_ms", "first_sound_ms", "local_silence_ms", "elapsed_ms",
] as const;
export const checks = ["classifier_called", "expert_called", "script_matched", "usage_complete", "fact_pass", "project_probe_pass"] as const;
export const initialFilters = { hours: "24", agent_version_id: "", intent: "", status: "", interview_mode: "" };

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
    failure_code?: typeof failures[number];
  };
};

export type VoiceReport = {
  generated_at: string;
  hours: number;
  limited: boolean;
  total: number;
  versions: string[];
  statuses: Record<string, number>;
  intents: Record<string, number>;
  metrics: Record<string, MetricValueView>;
  turns: VoiceTurn[];
};

type VoiceFilters = Omit<typeof initialFilters, "interview_mode"> & { interview_mode?: string };

export function voicePath(workspaceId: string, filters: VoiceFilters) {
  const { hours, agent_version_id, intent, status, interview_mode = "" } = filters;
  if (!windows.some(v => v === hours)
    || (intent && !intents.some(v => v === intent))
    || (status && !statuses.some(v => v === status))
    || (interview_mode !== "" && !interviewMode(interview_mode))
    || (agent_version_id && !/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(agent_version_id))) {
    throw new Error("Invalid voice filters");
  }
  const query = new URLSearchParams({ hours });
  if (agent_version_id) query.set("agent_version_id", agent_version_id);
  if (intent) query.set("intent", intent);
  if (status) query.set("status", status);
  if (interview_mode) query.set("interview_mode", interview_mode);
  return `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/evaluations/voice?${query}`;
}

export function measured(metric?: MetricValueView): number | null {
  if (!metric || metric.status !== "AVAILABLE" || !(metric.sample_count > 0)) return null;
  const raw = metric.value;
  if (raw == null || (typeof raw === "string" && !raw.trim())) return null;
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
  const data = await request(voicePath(workspace, filters), signal);
  if (!signal.aborted) return data;
}

export function voiceFormat(locale: string) {
  const numeric = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const currency = new Intl.NumberFormat(locale, { style: "currency", currency: "CNY", maximumFractionDigits: 6 });
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 });
  return {
    ms: (n?: number | null) => n != null && Number.isFinite(n) ? numeric.format(n) + " ms" : "—",
    rate: (n: number) => percent.format(n),
    cost: (n: number | null) => n != null && Number.isFinite(n) ? currency.format(n) : "—",
  };
}
