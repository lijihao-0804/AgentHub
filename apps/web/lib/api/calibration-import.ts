import { apiBaseUrl } from "@/lib/api/client";

export const maxImportBytes = 8 * 1024 * 1024;
type Auth = { workspaceId: string; accessToken: string; userId: string; connected: boolean; permissions: string[] | null };
type Batch = { body: string; samples: number; holdout: number; expires: number; hasOrigin: boolean };
export type ImportPreview = {
  sample_count: number;
  holdout_count: number;
  holdout_families: number;
  expires_at: string;
  route: "BOUND_WORKER" | "SIGNED_OFFLINE_V2" | "OFFLINE_V2_FORMAT" | "OTHER_FORMAT";
  minimum_negative_families: { HIGH: 59; CRITICAL: 149 };
};

const uuid = (v: unknown): v is string =>
  typeof v === "string" && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(v);
const digest = (v: unknown) => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const text = (v: unknown, max = 128): v is string =>
  typeof v === "string" && !!v.trim() && Array.from(v.trim()).length <= max;
function deadline(v: unknown) {
  if (typeof v !== "string" ||
    !/^\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)$/.test(v)) return NaN;
  // Date.parse alone normalizes impossible dates such as February 30.
  const day = v.slice(0, 10);
  const midnight = new Date(day);
  return Number.isFinite(midnight.getTime()) && midnight.toISOString().startsWith(day) ? Date.parse(v) : NaN;
}

// After native syntax validation every unquoted colon denotes one object member.
// JSON.parse collapses duplicates even when a key uses a different escape spelling.
function memberCount(json: string) {
  let count = 0, quoted = false;
  for (let i = 0; i < json.length; i++) {
    if (quoted && json[i] === "\\") i++;
    else if (json[i] === '"') quoted = !quoted;
    else if (!quoted && json[i] === ":") count++;
  }
  return count;
}

function fields(value: unknown, allowed: string[]): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value) &&
    Object.keys(value).every(k => allowed.includes(k));
}

export function canImport(auth: Auth) {
  return auth.connected && !!auth.accessToken && !!auth.workspaceId && !!auth.userId &&
    auth.permissions?.includes("evaluation_manage") === true;
}

// Only the explicit preview action reads the file. Never include parser diagnostics in UI errors.
export async function readBatch(file: File, userId: string, signal?: AbortSignal): Promise<Batch> {
  const size = file.size;
  if (!Number.isSafeInteger(size) || size < 1 || size > maxImportBytes) throw new Error("size");
  const bytes = await file.arrayBuffer();
  if (signal?.aborted) throw new Error("inactive");
  if (bytes.byteLength !== size) throw new Error("size");
  const source = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  const data: unknown = JSON.parse(source);
  if (!fields(data, ["profile_id", "model_profile_id", "scorer_id", "rubric_version_id", "model",
    "prompt_version", "language", "opaque_keys", "assigned_panel", "samples", "prediction_origin"]) ||
    data.opaque_keys !== true || !uuid(data.profile_id) || !uuid(data.rubric_version_id) ||
    (data.model_profile_id != null && !uuid(data.model_profile_id)) ||
    !["scorer_id", "model", "prompt_version", "language"].every(k => text(data[k]))) throw new Error("format");

  // This is a shape check only. The workspace verifies the submitted batch.
  const hasOrigin = Object.hasOwn(data, "prediction_origin");
  const origin = data.prediction_origin;
  if (hasOrigin && (!fields(origin, ["version", "judge_identity_hash", "evidence_hash", "signature"]) ||
    origin.version !== "panel-origin-v1" || !digest(origin.judge_identity_hash) || !digest(origin.evidence_hash) ||
    typeof origin.signature !== "string" || !/^[a-f0-9]{128}$/.test(origin.signature))) throw new Error("format");

  const panel = data.assigned_panel;
  if (!fields(panel, ["reviewers", "adjudicator", "expires_at"]) || !Array.isArray(panel.reviewers) ||
    panel.reviewers.length !== 2 || !(deadline(panel.expires_at) > Date.now())) throw new Error("panel");
  const seats = [...panel.reviewers, panel.adjudicator];
  if (!seats.every(s => fields(s, ["actor_id", "person_hash", "qualification_hash"]) &&
    uuid(s.actor_id) && s.actor_id.toLowerCase() !== userId.toLowerCase() &&
    digest(s.person_hash) && digest(s.qualification_hash)) ||
    ["actor_id", "person_hash", "qualification_hash"].some(k => new Set(seats.map(s => s[k].toLowerCase())).size !== 3))
    throw new Error("panel");

  const rows = data.samples;
  if (!Array.isArray(rows) || rows.length < 2 || rows.length > 500) throw new Error("samples");
  const keys = new Set<string>();
  let holdout = 0;
  for (const row of rows) {
    if (!fields(row, ["key", "split", "family_id", "prompt", "answer", "reference", "prediction"]) ||
      !text(row.key) || keys.has(row.key.trim()) || !text(row.family_id) ||
      (row.split !== "DEV" && row.split !== "HOLDOUT") ||
      (row.prediction !== "PASS" && row.prediction !== "REJECT") ||
      !["prompt", "answer", "reference"].every(k => text(row[k], 8192))) throw new Error("samples");
    keys.add(row.key.trim());
    if (row.split === "HOLDOUT") holdout++;
  }
  if (holdout < 2) throw new Error("samples");
  // Never reuse file text as a request body, even when the key counts agree.
  const body = JSON.stringify(data);
  if (memberCount(source) !== memberCount(body)) throw new Error("duplicate");
  return { body, samples: rows.length, holdout, expires: deadline(panel.expires_at), hasOrigin };
}

// The shared API client replays 401s. Neither of these identity-bound requests may be replayed.
async function postOnce(auth: Auth, batch: Batch, signal: AbortSignal, preview: boolean) {
  if (!canImport(auth) || signal.aborted || Date.now() >= batch.expires) throw new Error("inactive");
  const path = `/api/v1/workspaces/${encodeURIComponent(auth.workspaceId)}/evaluation/calibration-runs`;
  const response = await fetch(apiBaseUrl + path + (preview ? "/preview" : ""), {
    method: "POST", body: batch.body, signal, cache: "no-store", redirect: "error", credentials: "include",
    headers: { Authorization: `Bearer ${auth.accessToken}`, "Content-Type": "application/json" },
  });
  if (response.status !== (preview ? 200 : 201)) throw new Error("unconfirmed");
  return response.json();
}

export async function previewBatch(auth: Auth, batch: Batch, signal: AbortSignal): Promise<ImportPreview> {
  const result = await postOnce(auth, batch, signal, true);
  if (result?.sample_count !== batch.samples || result.holdout_count !== batch.holdout ||
    !Number.isSafeInteger(result.holdout_families) || result.holdout_families < 1 ||
    result.holdout_families > batch.holdout || deadline(result.expires_at) !== batch.expires ||
    !["BOUND_WORKER", "SIGNED_OFFLINE_V2", "OFFLINE_V2_FORMAT", "OTHER_FORMAT"].includes(result.route) ||
    (result.route === "SIGNED_OFFLINE_V2") !== batch.hasOrigin ||
    result.minimum_negative_families?.HIGH !== 59 || result.minimum_negative_families?.CRITICAL !== 149)
    throw new Error("invalid preview");
  // Only project the documented aggregate fields into component state.
  return {
    sample_count: result.sample_count, holdout_count: result.holdout_count,
    holdout_families: result.holdout_families, expires_at: result.expires_at,
    route: result.route, minimum_negative_families: { HIGH: 59, CRITICAL: 149 },
  };
}

export async function createBatch(auth: Auth, batch: Batch, signal: AbortSignal) {
  const summary = await postOnce(auth, batch, signal, false);
  if (!uuid(summary?.id)) throw new Error("unconfirmed");
  return summary.id;
}
