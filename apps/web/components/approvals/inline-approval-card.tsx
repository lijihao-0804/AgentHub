"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import { InlineError } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import {
  decideApproval,
  listRunApprovals,
  type Approval,
} from "@/lib/api/approvals";
import { toApiError, type ApiError } from "@/lib/api/client";

/**
 * Inline approval card inside the chat conversation pane.
 *
 * - If the current user has `approve_action`, lets them Approve / Deny directly
 *   in place without leaving the conversation.
 * - If the current user lacks `approve_action` (needs a higher-privilege approver),
 *   directs them to the Approvals inbox.
 */
export default function InlineApprovalCard({
  runId,
  onDecided,
}: {
  runId: string;
  onDecided: () => void;
}) {
  const { t, locale } = useI18n();
  const { workspaceId, accessToken, permissions } = useFrontendSession();
  const canDecide = Boolean(permissions?.includes("approve_action"));
  const isZh = locale === "zh-CN";

  const [pending, setPending] = useState<Approval[]>([]);
  const [loading, setLoading] = useState(false);
  const [submittingId, setSubmittingId] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);

  useEffect(() => {
    if (!canDecide || !workspaceId || !accessToken || !runId) return;
    let active = true;
    setLoading(true);
    setError(null);
    listRunApprovals(workspaceId, runId, accessToken)
      .then((items) => {
        if (!active) return;
        setPending(items.filter((a) => a.decision_status === "PENDING"));
      })
      .catch((err) => {
        if (active) setError(toApiError(err, t("errors.decideApproval")));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [canDecide, workspaceId, accessToken, runId]);

  async function handleDecision(approvalId: string, decision: "approve" | "deny") {
    if (!workspaceId || !accessToken) return;
    setSubmittingId(approvalId);
    setError(null);
    try {
      await decideApproval(workspaceId, approvalId, decision, accessToken);
      setPending((prev) => prev.filter((item) => item.id !== approvalId));
      onDecided();
    } catch (err) {
      setError(toApiError(err, t("errors.decideApproval")));
    } finally {
      setSubmittingId(null);
    }
  }

  if (!canDecide) {
    return (
      <div className="state-block state-inline">
        <p className="state-title">{t("appThread.conversation.waitingApproval")}</p>
        <p className="state-hint">
          {isZh
            ? "该高风险操作需要更高权限的审批人确认后才能继续执行。"
            : "This high-risk action requires a higher-privilege approver before continuing."}
        </p>
        <Link className="button button-primary" href="/approvals">
          {t("appThread.conversation.openApprovals")}
        </Link>
      </div>
    );
  }

  return (
    <div className="state-block state-inline">
      <p className="state-title">{t("appThread.conversation.waitingApproval")}</p>
      {loading && pending.length === 0 ? (
        <p className="state-hint">{isZh ? "正在加载待审批动作…" : "Loading pending action…"}</p>
      ) : pending.length === 0 ? (
        <>
          <p className="state-hint">{t("appThread.conversation.waitingApprovalHint")}</p>
          <Link className="button button-ghost" href="/approvals">
            {t("appThread.conversation.openApprovals")}
          </Link>
        </>
      ) : (
        pending.map((item) => {
          const busy = submittingId === item.id;
          return (
            <div key={item.id} className="inline-approval-item">
              <p className="state-hint">
                <strong>
                  <code>{item.tool_identity}</code>
                </strong>{" "}
                {Object.keys(item.canonical_arguments || {}).length > 0 && (
                  <code>{JSON.stringify(item.canonical_arguments)}</code>
                )}
              </p>
              <div className="approval-actions">
                <button
                  type="button"
                  className="button button-primary"
                  disabled={busy}
                  onClick={() => void handleDecision(item.id, "approve")}
                >
                  {busy
                    ? isZh
                      ? "执行中…"
                      : "Running…"
                    : isZh
                      ? "批准执行"
                      : "Approve"}
                </button>
                <button
                  type="button"
                  className="button button-ghost"
                  disabled={busy}
                  onClick={() => void handleDecision(item.id, "deny")}
                >
                  {isZh ? "拒绝" : "Deny"}
                </button>
              </div>
            </div>
          );
        })
      )}
      <InlineError error={error} fallback={t("errors.decideApproval")} />
    </div>
  );
}
