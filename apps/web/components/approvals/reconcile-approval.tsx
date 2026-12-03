"use client";

import { useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import { InlineError } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import {
  getExternalReceipt,
  reconcileApproval,
  type Approval,
  type ApprovalReceipt,
  type ReconcileConclusion,
} from "@/lib/api/approvals";
import { toApiError, type ApiError } from "@/lib/api/client";

type ReconRecord = {
  conclusion?: string;
  reconciled_by?: string;
  note?: string | null;
  reconciled_at?: string;
  receipt?: Record<string, unknown> | null;
};

/**
 * Minimal manual-reconciliation entry for an UNKNOWN_OUTCOME approval.
 *
 * Flow: fetch the read-only external receipt, pick a conclusion
 * (CONFIRMED_SUCCEEDED / CONFIRMED_NOT_EXECUTED), optionally add a note, submit.
 * The backend records the evidence and advances the Run out of NEEDS_ATTENTION
 * without ever re-dispatching the external write.
 */
export default function ReconcileApproval({
  approval,
  onReconciled,
}: {
  approval: Approval;
  onReconciled: () => void;
}) {
  const { locale } = useI18n();
  const isZh = locale === "zh-CN";
  const { workspaceId, accessToken, permissions } = useFrontendSession();
  const canDecide = Boolean(permissions?.includes("approve_action"));

  const [receipt, setReceipt] = useState<ApprovalReceipt | null>(null);
  const [loadingReceipt, setLoadingReceipt] = useState(false);
  const [conclusion, setConclusion] = useState<ReconcileConclusion>("CONFIRMED_SUCCEEDED");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [done, setDone] = useState(false);

  const recon = ((approval.safe_result as Record<string, unknown> | null)?.reconciliation ??
    null) as ReconRecord | null;

  async function fetchReceipt() {
    if (!workspaceId || !accessToken) return;
    setLoadingReceipt(true);
    setError(null);
    try {
      setReceipt(await getExternalReceipt(workspaceId, approval.id, accessToken));
    } catch (err) {
      setError(toApiError(err, ""));
    } finally {
      setLoadingReceipt(false);
    }
  }

  async function submit() {
    if (!workspaceId || !accessToken) return;
    setSubmitting(true);
    setError(null);
    try {
      await reconcileApproval(
        workspaceId,
        approval.id,
        { conclusion, receipt: receipt?.receipt ?? null, note: note.trim() || null },
        accessToken,
      );
      setDone(true);
      onReconciled();
    } catch (err) {
      setError(toApiError(err, ""));
    } finally {
      setSubmitting(false);
    }
  }

  // Already reconciled: show the persisted audit conclusion.
  if (recon) {
    return (
      <div className="state-block state-inline">
        <p className="state-title">{isZh ? "已完成人工核对" : "Manual reconciliation recorded"}</p>
        <p className="state-hint">
          {recon.conclusion === "CONFIRMED_SUCCEEDED"
            ? isZh
              ? "确认已执行"
              : "Confirmed executed"
            : isZh
              ? "确认未执行"
              : "Confirmed not executed"}
          {recon.reconciled_by ? ` · ${recon.reconciled_by}` : ""}
          {recon.reconciled_at ? ` · ${recon.reconciled_at}` : ""}
        </p>
        {recon.note ? <p className="state-hint">{recon.note}</p> : null}
      </div>
    );
  }

  if (done) {
    return (
      <p className="inline-notice" role="status">
        {isZh ? "核对结论已保存。" : "Reconciliation saved."}
      </p>
    );
  }

  if (!canDecide) {
    return (
      <p className="state-hint" role="note">
        {isZh ? "需要审批权限才能进行外部回执核对。" : "Approver permission is required to reconcile."}
      </p>
    );
  }

  return (
    <div className="state-block state-inline">
      <p className="state-title">{isZh ? "核对外部回执" : "Reconcile external receipt"}</p>
      <p className="state-hint">
        {isZh
          ? "先拉取外部回执，再据实选择结论；不会再次向外派发写操作。"
          : "Fetch the external receipt, then record a conclusion. The write is never re-dispatched."}
      </p>
      <div className="approval-actions">
        <button
          type="button"
          className="button button-ghost"
          disabled={loadingReceipt}
          onClick={() => void fetchReceipt()}
        >
          {loadingReceipt ? (isZh ? "拉取中…" : "Fetching…") : isZh ? "拉取外部回执" : "Fetch receipt"}
        </button>
      </div>
      {receipt && (
        <div className="state-hint">
          <p>
            <strong>{isZh ? "外部状态" : "External status"}:</strong> {receipt.external_status} ·{" "}
            {receipt.found ? (isZh ? "已找到" : "found") : isZh ? "未找到" : "not found"} · {receipt.source}
          </p>
          {receipt.receipt ? <code>{JSON.stringify(receipt.receipt)}</code> : null}
        </div>
      )}
      <div className="approval-actions">
        <button
          type="button"
          className={`button ${conclusion === "CONFIRMED_SUCCEEDED" ? "button-primary" : "button-ghost"}`}
          disabled={submitting}
          onClick={() => setConclusion("CONFIRMED_SUCCEEDED")}
        >
          {isZh ? "确认已执行" : "Confirm executed"}
        </button>
        <button
          type="button"
          className={`button ${conclusion === "CONFIRMED_NOT_EXECUTED" ? "button-primary" : "button-ghost"}`}
          disabled={submitting}
          onClick={() => setConclusion("CONFIRMED_NOT_EXECUTED")}
        >
          {isZh ? "确认未执行" : "Confirm not executed"}
        </button>
      </div>
      <textarea
        value={note}
        onChange={(event) => setNote(event.target.value)}
        placeholder={isZh ? "核对备注（可选）" : "Reconciliation note (optional)"}
        rows={2}
        maxLength={500}
      />
      <div className="approval-actions">
        <button
          type="button"
          className="button button-primary"
          disabled={submitting}
          onClick={() => void submit()}
        >
          {submitting ? (isZh ? "提交中…" : "Submitting…") : isZh ? "提交核对结论" : "Submit reconciliation"}
        </button>
      </div>
      <InlineError error={error} fallback={isZh ? "核对失败" : "Reconciliation failed"} />
    </div>
  );
}
