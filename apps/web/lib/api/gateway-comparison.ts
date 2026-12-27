import { apiRequest, type AuthInput } from "@/lib/api/client";

export const streamModes = ["off", "low", "high", "default", "unknown"] as const;

export type GatewayStreamMetrics = {
  content_n: number | null;
  p50_ms: number | null;
  p95_ms: number | null;
  stream_n?: number | null;
  reasoning_n?: number | null;
  reasoning_to_content_n?: number | null;
  reasoning_to_content_p50_ms?: number | null;
  reasoning_to_content_p95_ms?: number | null;
  connection_n?: number | null;
  connection_reused_n?: number | null;
  connection_wait_n?: number | null;
  connection_wait_p50_ms?: number | null;
  connection_wait_p95_ms?: number | null;
  tokens_per_second: number | null;
  graded: number | null;
  correct: number | null;
};

export type GatewayComparisonRow = GatewayStreamMetrics & {
  run_id: string;
  variant_id: string;
  model: string | null;
  adapter: string | null;
  mode: string | null;
  signature: string | null;
  parity: "match" | "mismatch" | "unknown";
  cases: number | null;
  failures: number | null;
  timeouts: number | null;
  truncated: number | null;
  protocol_errors: number | null;
  by_mode?: (GatewayStreamMetrics & { mode: typeof streamModes[number] })[];
  cache_ratio: number | null;
  cost_per_case: number | string | null;
  currency: string | null;
  cache_savings: number | string | null;
  tool_cases: number | null;
  tool_args_ok: number | null;
  tool_success: number | null;
};

export type GatewayComparison = {
  rows: GatewayComparisonRow[];
  production_signature: string | null;
};

export async function getGatewayComparison(
  input: AuthInput, runIds: string[], productionVersionId?: string,
): Promise<GatewayComparison> {
  const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
  if (!runIds.length || runIds.length > 4 || new Set(runIds).size !== runIds.length ||
      runIds.some(id => !uuid.test(id)) || (productionVersionId && !uuid.test(productionVersionId))) {
    throw new Error("Invalid comparison selection");
  }
  const query = new URLSearchParams();
  for (const id of runIds) query.append("run_id", id);
  if (productionVersionId) query.set("production_version_id", productionVersionId);
  const path = `/api/v1/workspaces/${encodeURIComponent(input.workspaceId)}/evaluation/gateway-comparison`;
  const data = await apiRequest<GatewayComparison>(`${path}?${query}`, input.accessToken, { signal: input.signal });
  const label = (value: unknown) => value == null || typeof value === "string";
  if (!Array.isArray(data?.rows) || !label(data.production_signature) || data.rows.some(row =>
    !row || !runIds.includes(row.run_id) || !uuid.test(row.variant_id) ||
    (row.by_mode != null && (!Array.isArray(row.by_mode) ||
      row.by_mode.some(bucket => !bucket || !streamModes.includes(bucket.mode)))) ||
    ![row.signature, row.model, row.adapter, row.mode, row.currency].every(label) ||
    !["match", "mismatch", "unknown"].includes(row.parity))) {
    throw new Error("Unexpected comparison response");
  }
  return data;
}
