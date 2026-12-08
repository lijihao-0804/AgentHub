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
  evidence_kind?: "VERIFIED_RECEIPT" | "MANUAL_DECLARATION";
};

/** Record the evidence and conclusion for an action with an unknown outcome. */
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
  const [manual, setManual] = useState(false);
  const [conclusion, setConclusion] = useState<ReconcileConclusion>("CONFIRMED_SUCCEEDED");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [done, setDone] = useState(false);

  const recon = ((approval.safe_result as Record<string, unknown> | null)?.reconciliation ??
    null) as ReconRecord | null;
  const selectedConclusion = manual ? conclusion : receipt?.verified_conclusion;

  async function fetchReceipt() {
    if (!workspaceId || !accessToken) return;
    setLoadingReceipt(true);
    setReceipt(null);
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
    if (!workspaceId || !accessToken || !selectedConclusion || (manual && !note.trim())) return;
    setSubmitting(true);
    setError(null);
    try {
      await reconcileApproval(
        workspaceId,
        approval.id,
        { conclusion: selectedConclusion, manual, note: note.trim() || null },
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
        <p className="state-title">
          {recon.evidence_kind === "VERIFIED_RECEIPT"
            ? isZh ? "已核验外部回执" : "External receipt verified"
            : isZh ? "已记录人工核对" : "Manual reconciliation recorded"}
        </p>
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
          ? "查询可核验的外部回执，或记录有依据的人工声明。"
          : "Check for a verifiable external receipt or record a supported human declaration."}
      </p>
      <div className="approval-actions">
        <button
          type="button"
          className="button button-ghost"
          disabled={loadingReceipt || submitting}
          onClick={() => void fetchReceipt()}
        >
          {loadingReceipt ? (isZh ? "拉取中…" : "Fetching…") : isZh ? "拉取外部回执" : "Fetch receipt"}
        </button>
      </div>
      {receipt ? (
        <div className="state-hint">
          <p>
            <strong>{isZh ? "外部状态" : "External status"}:</strong> {receipt.external_status} ·{" "}
            {receipt.found ? (isZh ? "已找到" : "found") : isZh ? "未找到" : "not found"} · {receipt.source}
          </p>
          <p>
            {receipt.verified_conclusion === "CONFIRMED_SUCCEEDED"
              ? isZh ? "回执确认已执行" : "Receipt confirms execution"
              : receipt.verified_conclusion === "CONFIRMED_NOT_EXECUTED"
                ? isZh ? "回执确认未执行" : "Receipt confirms no execution"
                : isZh ? "暂无可核验结论" : "No verified conclusion available"}
          </p>
          {receipt.receipt ? <code>{JSON.stringify(receipt.receipt)}</code> : null}
        </div>
      ) : null}
      <label>
        <input
          type="checkbox"
          checked={manual}
          disabled={submitting}
          onChange={(event) => setManual(event.target.checked)}
        />{" "}
        {isZh ? "以人工声明提交" : "Submit a human declaration"}
      </label>
      {manual ? <div className="approval-actions">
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
      </div> : null}
      <textarea
        value={note}
        onChange={(event) => setNote(event.target.value)}
        aria-label={isZh ? "核对依据或备注" : "Reconciliation basis or note"}
        placeholder={manual
          ? isZh ? "人工声明的依据（必填）" : "Basis for the declaration (required)"
          : isZh ? "核对备注（可选）" : "Reconciliation note (optional)"}
        rows={2}
        maxLength={500}
      />
      <div className="approval-actions">
        <button
          type="button"
          className="button button-primary"
          disabled={loadingReceipt || submitting || !selectedConclusion || (manual && !note.trim())}
          onClick={() => void submit()}
        >
          {submitting ? (isZh ? "提交中…" : "Submitting…") : isZh ? "提交核对结论" : "Submit reconciliation"}
        </button>
      </div>
      <InlineError error={error} fallback={isZh ? "核对失败" : "Reconciliation failed"} />
    </div>
  );
}
