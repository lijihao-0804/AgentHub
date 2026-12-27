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
  return apiRequest<ApprovalPreference>(preferenceUrl(auth), auth.accessToken, { signal: auth.signal });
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
  // Only inbox/detail responses carry voting metadata. Run history is frozen.
  proposal_round?: number | null;
  required_approvals?: 1 | 2;
  first_approved_at?: string | null;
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

export function voteProgress(item: Approval, zh: boolean): string | null {
  if (item.decision_status !== "PENDING" || item.required_approvals !== 2) return null;
  if (item.first_approved_at) return zh ? "已同意 1/2 · 等待另一位审批人" : "1/2 votes · Waiting for another approver";
  return zh ? "已同意 0/2 · 需要两位审批人" : "0/2 votes · Two approvers required";
}

export async function pendingRunApprovals(workspaceId: string, runId: string, accessToken: string) {
  const history = await listRunApprovals(workspaceId, runId, accessToken);
  const pending = history.filter(row => row.decision_status === "PENDING");
  const details = await Promise.all(pending.map(row => apiRequest<Approval>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(row.id)}`,
    accessToken,
  )));
  return details.filter(row => row.run_id === runId && row.decision_status === "PENDING");
}

export function sameApprovalRound(first: Approval, row: Approval): boolean {
  return first.decision_status === "PENDING" && row.decision_status === "PENDING" &&
    first.workspace_id === row.workspace_id && first.run_id === row.run_id &&
    first.proposal_round != null && first.proposal_round === row.proposal_round;
}

export async function decideApprovalBatch(
  workspaceId: string, rows: Approval[], decision: "approve" | "deny", accessToken: string, reason?: string,
) {
  const ids = rows.map(row => row.id);
  if (rows.length < 2 || rows.length > 50 || new Set(ids).size !== rows.length ||
      rows.some(row => row.workspace_id !== workspaceId || !sameApprovalRound(rows[0], row))) {
    throw new ApiError("INVALID_APPROVAL_BATCH", "Select pending actions from the same run and round.", 409);
  }
  return apiRequest<{ items: Approval[]; run_id: string; run_status: string }>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/batch`, accessToken,
    { method: "POST", body: {
      approval_ids: ids, decision: decision === "approve" ? "APPROVED" : "DENIED",
      ...(decision === "deny" && reason ? { reason } : {}),
    } },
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
  verified_conclusion: ReconcileConclusion | null;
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

/** Record a verified conclusion or an explicit human declaration. */
export function reconcileApproval(
  workspaceId: string,
  approvalId: string,
  body: { conclusion: ReconcileConclusion; manual: boolean; note?: string | null },
  accessToken: string,
): Promise<ApprovalDecision> {
  return apiRequest<ApprovalDecision>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}/reconcile`,
    accessToken,
    { method: "POST", body },
  );
}
