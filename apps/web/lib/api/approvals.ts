import { apiRequest, ApiError, type AuthInput } from "@/lib/api/client";

export { ApiError as ApprovalApiError };

export const delegationLevels = ["MANUAL", "LOW", "MEDIUM"] as const;
export type DelegationLevel = typeof delegationLevels[number];
export type ApprovalPreference = {
  level: DelegationLevel;
  effective_level: DelegationLevel;
  identity_ceiling: DelegationLevel;
  max_auto_denials: number;
};

function preferenceUrl(auth: AuthInput) {
  return `/api/v1/workspaces/${encodeURIComponent(auth.workspaceId)}/approval-preferences/me`;
}

export function getApprovalPreference(auth: AuthInput) {
  return apiRequest<ApprovalPreference>(preferenceUrl(auth), auth.accessToken);
}

export function saveApprovalPreference(auth: AuthInput, body: Pick<ApprovalPreference, "level" | "max_auto_denials">) {
  return apiRequest<ApprovalPreference>(preferenceUrl(auth), auth.accessToken, { method: "PUT", body });
}

export type Approval = {
  id: string;
  workspace_id: string;
  run_id: string;
  agent_version_id: string;
  logical_action_id: string;
  tool_revision_id: string | null;
  tool_identity: string;
  canonical_arguments: Record<string, unknown>;
  canonical_args_hash: string;
  decision_status: string;
  decision_source?: "HUMAN" | "DELEGATED" | null;
  routing_reason?: string | null;
  execution_status: string;
  requested_by: string;
  decided_by: string | null;
  decided_at: string | null;
  claimed_at: string | null;
  executed_at: string | null;
  expires_at: string | null;
  failure_code: string | null;
  safe_failure_message: string | null;
  safe_result: Record<string, unknown> | null;
  execution_attempt_count: number;
  created_at: string;
  updated_at: string;
};

export type ApprovalDecision = {
  approval: Approval;
  run_id: string;
  run_status: string;
};

export type ApprovalDecisionTab = "PENDING" | "DECIDED";

export type ApprovalList = {
  items: Approval[];
  total: number;
};

/**
 * Paged approval inbox. `decision` narrows to a tab (PENDING = undecided,
 * DECIDED = every terminal decision); without it the endpoint returns the
 * whole workspace history. Newest first.
 */
export function listApprovals(
  workspaceId: string,
  accessToken: string,
  options: { decision?: ApprovalDecisionTab; limit?: number; offset?: number } = {},
): Promise<ApprovalList> {
  const params = new URLSearchParams();
  if (options.decision) params.set("decision", options.decision);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  const query = params.toString();
  return apiRequest<ApprovalList | Approval[]>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals${query ? `?${query}` : ""}`,
    accessToken,
  ).then((response) =>
    // Some API builds return a bare array; normalize so the page never sets
    // its list state to `undefined` and crashes on `approvals.some(...)`.
    Array.isArray(response) ? { items: response, total: response.length } : response,
  );
}

/**
 * Run-scoped approvals from the runtime API. The backend already orders
 * them by (created_at, id), so the newest PENDING entry is the action the
 * run is currently waiting on. Same Approval contract as the inbox.
 */
export function listRunApprovals(
  workspaceId: string,
  runId: string,
  accessToken: string,
): Promise<Approval[]> {
  return apiRequest<Approval[]>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/agent-runs/${encodeURIComponent(runId)}/approvals`,
    accessToken,
  );
}

export function decideApproval(
  workspaceId: string,
  approvalId: string,
  decision: "approve" | "deny",
  accessToken: string,
  options: { reason?: string } = {},
): Promise<ApprovalDecision> {
  // The reason rides in the body and lands in the decision's audit entry;
  // the backend treats it as optional so older callers keep working.
  const body =
    decision === "deny" && options.reason ? { reason: options.reason } : {};
  return apiRequest<ApprovalDecision>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}/${decision}`,
    accessToken,
    { method: "POST", body },
  );
}

export type ApprovalReceipt = {
  logical_action_id: string;
  idempotency_key: string;
  found: boolean;
  external_status: string;
  receipt: Record<string, unknown> | null;
  source: string;
  retrieved_at: string;
};

export type ReconcileConclusion = "CONFIRMED_SUCCEEDED" | "CONFIRMED_NOT_EXECUTED";

/**
 * Read-only external receipt lookup for an UNKNOWN_OUTCOME approval. Never
 * mutates state or re-dispatches the write; it only surfaces what the external
 * system reports for this logical action.
 */
export function getExternalReceipt(
  workspaceId: string,
  approvalId: string,
  accessToken: string,
): Promise<ApprovalReceipt> {
  return apiRequest<ApprovalReceipt>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}/external-receipt`,
    accessToken,
  );
}

/**
 * Close an UNKNOWN_OUTCOME by recording the external receipt and a definitive
 * conclusion. The backend advances the Run out of NEEDS_ATTENTION without ever
 * re-dispatching the external write.
 */
export function reconcileApproval(
  workspaceId: string,
  approvalId: string,
  body: { conclusion: ReconcileConclusion; receipt?: Record<string, unknown> | null; note?: string | null },
  accessToken: string,
): Promise<ApprovalDecision> {
  return apiRequest<ApprovalDecision>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}/reconcile`,
    accessToken,
    { method: "POST", body },
  );
}
