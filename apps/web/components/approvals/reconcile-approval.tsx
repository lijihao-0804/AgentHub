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
  const { locale, formatDateTime } = useI18n();
  const isZh = locale === "zh-CN";
  const { workspaceId, accessToken, permissions } = useFrontendSession();
  const canReconcile = Boolean(permissions?.includes("reconcile_action"));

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
        </p>
        {recon.reconciled_by && <p className="state-hint">{recon.reconciled_by}</p>}
        {recon.reconciled_at && (
          <p className="state-hint">
            <time dateTime={recon.reconciled_at}>{formatDateTime(recon.reconciled_at)}</time>
          </p>
        )}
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

  if (!canReconcile) {
    return (
      <p className="state-hint" role="note">
        {isZh ? "需要核对权限才能记录结论。" : "You need reconciliation permission to record an outcome."}
      </p>
    );
  }

  return (
    <div className="state-block state-inline approval-reconcile">
      <h4 className="state-title">{isZh ? "核对执行结果" : "Verify execution outcome"}</h4>
      <p className="state-hint">
        {isZh
          ? "查询外部回执，或填写人工核对的依据。"
          : "Check for an external receipt or document the evidence you reviewed."}
      </p>
      <div className="approval-actions">
        <button
          type="button"
          className="button button-ghost"
          disabled={loadingReceipt || submitting}
          onClick={() => void fetchReceipt()}
        >
          {loadingReceipt ? (isZh ? "查询中…" : "Checking…") : isZh ? "查询回执" : "Check for receipt"}
        </button>
      </div>
      {receipt ? (
        <div className="approval-receipt">
          <dl>
            <div><dt>{isZh ? "回执" : "Receipt"}</dt><dd>{receipt.found ? (isZh ? "已找到" : "Found") : isZh ? "未找到" : "Missing"}</dd></div>
            <div><dt>{isZh ? "外部状态" : "External status"}</dt><dd>{receipt.external_status}</dd></div>
            <div><dt>{isZh ? "来源" : "Source"}</dt><dd>{receipt.source}</dd></div>
          </dl>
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
        {isZh ? "记录人工核对结果" : "Record a manual finding"}
      </label>
      {manual ? <div className="approval-actions">
        <button
          type="button"
          className={`button ${conclusion === "CONFIRMED_SUCCEEDED" ? "button-primary" : "button-ghost"}`}
          disabled={submitting}
          aria-pressed={conclusion === "CONFIRMED_SUCCEEDED"}
          onClick={() => setConclusion("CONFIRMED_SUCCEEDED")}
        >
          {isZh ? "确认已执行" : "Confirm executed"}
        </button>
        <button
          type="button"
          className={`button ${conclusion === "CONFIRMED_NOT_EXECUTED" ? "button-primary" : "button-ghost"}`}
          disabled={submitting}
          aria-pressed={conclusion === "CONFIRMED_NOT_EXECUTED"}
          onClick={() => setConclusion("CONFIRMED_NOT_EXECUTED")}
        >
          {isZh ? "确认未执行" : "Confirm not executed"}
        </button>
      </div> : null}
      <textarea
        value={note}
        onChange={(event) => setNote(event.target.value)}
        aria-label={manual ? (isZh ? "核对依据（必填）" : "Evidence (required)") : (isZh ? "核对备注（可选）" : "Note (optional)")}
        placeholder={manual
          ? isZh ? "填写核对依据" : "Describe the evidence"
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
