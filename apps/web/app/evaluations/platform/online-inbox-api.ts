import { apiRequest, type AuthInput } from "@/lib/api/client";
import type { Feedback, FeedbackCategory } from "@/lib/api/feedback";

export const pageSize = 10;
export type Group = "risk" | "ordinary";
export type Signal = "RUN_FAILURE" | "NEEDS_ATTENTION" | "CANCELLED" | "EMPTY_OUTPUT"
  | "SAFETY_VIOLATION" | "REFUSAL" | "NEGATIVE_FEEDBACK";

export type Sample = {
  sample_id: string;
  policy_id: string;
  run_id: string;
  created_at: string;
  run_status: string;
  group: Group;
  signals: Signal[];
  feedback_id: string | null;
  feedback_status: Feedback["status"] | null;
  review_version: number | null;
  imported_version_id: string | null;
};

export function canUseInbox(permissions: string[] | null) {
  return ["workspace_read", "evaluation_read", "evaluation_manage"].every(p => permissions?.includes(p));
}

export function nextAction(row: Sample) {
  if (row.imported_version_id) return "imported";
  if (!row.feedback_id && !row.feedback_status && row.review_version === null) return "correct";
  if (row.feedback_id && row.review_version !== null && Number.isSafeInteger(row.review_version) && row.review_version >= 1) {
    if (row.feedback_status === "PENDING") return "review";
    if (row.feedback_status === "APPROVED") return "import";
  }
  return null;
}

function base(auth: AuthInput) {
  return `/api/v1/workspaces/${encodeURIComponent(auth.workspaceId)}`;
}

export function listSamples(auth: AuthInput, group: Group, offset: number) {
  return apiRequest<{ items: Sample[]; has_more: boolean }>(
    `${base(auth)}/evaluation/online-inbox?group=${group}&limit=${pageSize}&offset=${offset}`,
    auth.accessToken,
    { signal: auth.signal },
  );
}

// The inbox deliberately omits the feedback text. Never fetch the run's full feedback list.
export async function sendCorrection(auth: AuthInput, row: Sample, category: FeedbackCategory, answer: string) {
  if (nextAction(row) !== "correct" || !answer.trim()) throw new Error("Invalid correction");
  await apiRequest(`${base(auth)}/evaluation/online-inbox/${encodeURIComponent(row.sample_id)}/feedback`,
    auth.accessToken, {
      method: "POST",
      body: { rating: -1, category, comment: "", corrected_answer: answer.trim() },
    });
}

export async function reviewCorrection(auth: AuthInput, row: Sample, decision: "APPROVED" | "REJECTED") {
  if (!row.feedback_id || nextAction(row) !== "review") throw new Error("Review unavailable");
  await apiRequest(`${base(auth)}/feedback/${encodeURIComponent(row.feedback_id)}/review`, auth.accessToken, {
    method: "POST",
    body: { expected_version: row.review_version, decision },
  });
}

export async function importCorrection(auth: AuthInput, row: Sample, datasetId: string, versionId: string) {
  if (!row.feedback_id || nextAction(row) !== "import" || !datasetId || !versionId) throw new Error("Import unavailable");
  return apiRequest<{ id: string; dataset_id: string }>(
    `${base(auth)}/feedback/${encodeURIComponent(row.feedback_id)}/import-dev`, auth.accessToken, {
      method: "POST",
      body: { dataset_id: datasetId, base_version_id: versionId, expected_review_version: row.review_version },
    });
}
