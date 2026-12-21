import { useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import type { Approval } from "@/lib/api/approvals";

/** The inbox exposes the time of the first vote, not its author. Only attribute
 * a vote to this actor after their own successful approval response. */
export function useApprovalVotes() {
  const { workspaceId, sessionId, userId } = useFrontendSession();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [votes, setVotes] = useState<ReadonlySet<string>>(() => new Set());
  const key = (row: Approval) => JSON.stringify([sessionId, workspaceId, userId, row.id]);

  function rememberVotes(rows: Approval[]) {
    const pending = rows.filter(row => row.decision_status === "PENDING" && row.required_approvals === 2);
    if (pending.length) setVotes(previous => new Set([...previous, ...pending.map(key)]));
  }

  function approvalBlock(row: Approval) {
    if (row.decision_status !== "PENDING") return null;
    if (userId && row.requested_by === userId) {
      return zh ? "申请人不能批准自己的操作。" : "You cannot approve your own request.";
    }
    if (votes.has(key(row))) {
      return zh ? "你已投票，需由另一位审批人确认。" : "Your vote is recorded. Another approver must confirm.";
    }
    return null;
  }

  return { approvalBlock, rememberVotes };
}
