"use client";

import Link from "next/link";
import { useCallback, useDeferredValue, useEffect, useRef, useState } from "react";

import StatusBadge from "@/components/ui/status-badge";
import PersonalApprovalPreference from "@/components/approvals/personal-preference";
import ReconcileApproval from "@/components/approvals/reconcile-approval";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import {
  CatalogEmptyNotice,
  CatalogPageHeader,
  CatalogToolbar,
} from "@/components/catalog/catalog-layout";
import { toolLabel } from "@/components/approvals/tool-label";
import TechnicalDetails from "@/components/ui/technical-details";
import { ApiError, errorHintKey, toApiError } from "@/lib/api/client";
import { Approval, decideApproval, decideApprovalBatch, listApprovals, sameApprovalRound, voteProgress } from "@/lib/api/approvals";
import { useApprovalVotes } from "@/hooks/use-approval-votes";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";

type DecisionState = { approvalId: string; decision: "approve" | "deny" } | null;

/** Poll cadence for the approvals inbox while decisions are pending. */
const APPROVALS_POLL_MS = 5000;
const EXPIRY_CLOCK_TOLERANCE_MS = 60_000;

/** Client-side counts over the currently loaded list; no aggregate API exists. */
function countSummary(approvals: Approval[]) {
  const pending = approvals.filter((a) => a.decision_status === "PENDING").length;
  const approved = approvals.filter((a) => a.decision_status === "APPROVED").length;
  const denied = approvals.filter((a) => a.decision_status === "DENIED").length;
  const expired = approvals.filter((a) => a.decision_status === "EXPIRED").length;
  const needsAttention = approvals.filter((a) => a.execution_status === "UNKNOWN_OUTCOME").length;
  return { pending, approved, denied, expired, needsAttention };
}

export default function ApprovalsPage() {
  const { t, locale, errorText, statusLabel, formatCount, formatDateTime, formatDurationMs } = useI18n();
  const { workspaceId, accessToken, connected, permissions, sessionId } = useFrontendSession();
  const { approvalBlock, rememberVotes } = useApprovalVotes();
  const cannotDecide = !permissions?.includes("approve_action");
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [error, setError] = useState<ApiError | null>(null);
  const [decisionError, setDecisionError] = useState<{ approvalId: string; error: ApiError } | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [batchReason, setBatchReason] = useState("");
  const [decisionState, setDecisionState] = useState<DecisionState>(null);
  const [lastDecisionId, setLastDecisionId] = useState<string | null>(null);
  /** The approval currently showing its deny-reason prompt, if any. */
  const [denyPromptId, setDenyPromptId] = useState<string | null>(null);
  const [denyReason, setDenyReason] = useState("");
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [clockNowMs, setClockNowMs] = useState(() => Date.now());
  /** Which inbox slice is on display; server-side filter via ?decision=. */
  const [decisionTab, setDecisionTab] = useState<"PENDING" | "ALL">("PENDING");
  const [total, setTotal] = useState<number | null>(null);
  const [search, setSearch] = useState("");
  const deferredSearch = useDeferredValue(search);
  /** Generation of the list request; a stale workspace's response never lands. */
  const generationRef = useRef(0);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;
  useEffect(() => {
    generationRef.current += 1;
    pagedRef.current = false;
    setSelected([]);
    setBatchReason("");
    setApprovals([]);
    setTotal(null);
    setLoaded(false);
    setLoading(false);
    setError(null);
    setDecisionState(null);
    setDecisionError(null);
    setDenyPromptId(null);
    setDenyReason("");
    setLastDecisionId(null);
    setSearch("");
  }, [sessionId]);
  /** True once the user paged past the first page; polling then pauses so a
   * refresh never collapses an expanded list back to page one. */
  const pagedRef = useRef(false);
  const PAGE_SIZE = 50;
  /** Live workspace identity, for guarding decision write-backs. */
  const workspaceRef = useRef(workspaceId);
  workspaceRef.current = workspaceId;
  const hasPendingExpirations = approvals.some(
    (approval) => approval.decision_status === "PENDING" && approval.expires_at,
  );
  const copy = locale === "zh-CN"
    ? {
        searchLabel: "搜索已加载的审批",
        searchPlaceholder: "搜索工具、运行 ID、动作 ID 或状态",
        clearSearch: "清空搜索",
        result: (visible: number, loaded: number) => `已加载 ${loaded} 条，匹配 ${visible} 条`,
        noMatch: "没有匹配的审批",
        noMatchHint: "换个关键词，或清空搜索。",
        summary: "审批概览",
        pendingTotal: "待审批总数",
        allTotal: "审批总数",
        loadedHere: "已加载",
        needsAttention: "执行结果未知（已加载）",
        requestTime: "申请时间",
        openRun: "查看运行",
      }
    : {
        searchLabel: "Search loaded approvals",
        searchPlaceholder: "Search tool, run ID, action ID, or status",
        clearSearch: "Clear search",
        result: (visible: number, loaded: number) => `${visible} matches in ${loaded} loaded`,
        noMatch: "No matching approvals",
        noMatchHint: "Try another search or clear it.",
        summary: "Approval overview",
        pendingTotal: "Total pending",
        allTotal: "Total approvals",
        loadedHere: "Loaded",
        needsAttention: "Unknown outcome (loaded)",
        requestTime: "Requested",
        openRun: "View run",
      };

  useEffect(() => {
    if (!hasPendingExpirations) return;
    const refreshClock = () => setClockNowMs(Date.now());
    const interval = window.setInterval(refreshClock, 30_000);
    document.addEventListener("visibilitychange", refreshClock);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", refreshClock);
    };
  }, [hasPendingExpirations]);

  const refresh = useCallback(async () => {
    if (!connected) return;
    const generation = (generationRef.current += 1);
    const requestSessionId = sessionId;
    setError(null);
    setLoading(true);
    try {
      const page = await listApprovals(workspaceId, accessToken, {
        decision: decisionTab === "PENDING" ? "PENDING" : undefined,
        limit: PAGE_SIZE,
        offset: 0,
      });
      if (generationRef.current !== generation || activeSessionRef.current !== requestSessionId) return;
      pagedRef.current = false;
      setApprovals(page.items ?? []);
      setTotal(page.total);
      setLoaded(true);
    } catch (caught) {
      if (generationRef.current !== generation || activeSessionRef.current !== requestSessionId) return;
      setError(toApiError(caught, ""));
    } finally {
      if (generationRef.current === generation && activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, decisionTab, sessionId]);

  const loadMore = useCallback(async () => {
    if (!connected) return;
    const generation = (generationRef.current += 1);
    const requestSessionId = sessionId;
    setError(null);
    setLoading(true);
    try {
      const page = await listApprovals(workspaceId, accessToken, {
        decision: decisionTab === "PENDING" ? "PENDING" : undefined,
        limit: PAGE_SIZE,
        offset: approvals.length,
      });
      if (generationRef.current !== generation || activeSessionRef.current !== requestSessionId) return;
      pagedRef.current = true;
      setApprovals((current) => [...current, ...(page.items ?? [])]);
      setTotal(page.total);
      setLoaded(true);
    } catch (caught) {
      if (generationRef.current !== generation || activeSessionRef.current !== requestSessionId) return;
      setError(toApiError(caught, ""));
    } finally {
      if (generationRef.current === generation && activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, decisionTab, approvals.length, sessionId]);

  function switchDecisionTab(tab: "PENDING" | "ALL") {
    if (tab === decisionTab) return;
    pagedRef.current = false;
    setDenyPromptId(null);
    setDenyReason("");
    setDecisionTab(tab);
    setSelected([]);
    setBatchReason("");
    setApprovals([]);
    setTotal(null);
    setLoaded(false);
  }

  useEffect(() => {
    if (connected && !loaded) void refresh();
  }, [connected, loaded, refresh]);

  useEffect(() => {
    if (!connected) setLoaded(false);
  }, [connected]);

  // Poll even when the inbox is currently empty: otherwise the first new
  // approval would never be discovered while this page stays open. Once the
  // user has paged deeper, polling pauses — a page-one refresh would throw
  // away the loaded history.
  useEffect(() => {
    if (!connected) return;
    const interval = window.setInterval(() => {
      if (!document.hidden && !pagedRef.current) void refresh();
    }, APPROVALS_POLL_MS);
    const onVisible = () => {
      if (!document.hidden) void refresh();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [connected, refresh]);

  async function decide(approvalId: string, decision: "approve" | "deny", reason?: string, batch?: Approval[]) {
    if (cannotDecide || decisionState) return;
    const targets = batch ?? approvals.filter(row => row.id === approvalId);
    if (decision === "approve" && targets.some(approvalBlock)) return;
    setDecisionError(null);
    setLastDecisionId(null);
    setDecisionState({ approvalId, decision });
    const requestWorkspace = workspaceRef.current;
    const requestSessionId = sessionId;
    try {
      const items = batch
        ? (await decideApprovalBatch(workspaceId, batch, decision, accessToken, reason)).items
        : [(await decideApproval(workspaceId, approvalId, decision, accessToken, { reason })).approval];
      if (workspaceRef.current !== requestWorkspace || activeSessionRef.current !== requestSessionId) return;
      // An inbox poll that started before this decision must not overwrite its
      // result with the old PENDING row.
      generationRef.current += 1;
      setLoading(false);
      if (decision === "approve") rememberVotes(items);
      const changes = new Map(items.map(row => [row.id, row]));
      setApprovals(current => current.map(row => changes.get(row.id) ?? row));
      setSelected([]);
      setBatchReason("");
      setLastDecisionId(approvalId);
    } catch (caught) {
      if (workspaceRef.current !== requestWorkspace || activeSessionRef.current !== requestSessionId) return;
      const apiError = toApiError(caught, "");
      setDecisionError({ approvalId, error: apiError });
    } finally {
      if (workspaceRef.current === requestWorkspace && activeSessionRef.current === requestSessionId) setDecisionState(null);
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page operations-approvals">
        <header className="page-header">
          <h1>{t("approvals.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.approvals" />
      </div>
    );
  }

  const counts = countSummary(approvals);
  const hint = error ? errorHintKey(error) : null;
  const normalizedSearch = deferredSearch.trim().toLocaleLowerCase(locale);
  const filteredApprovals = normalizedSearch
    ? approvals.filter((approval) =>
        [
          approval.tool_identity,
          approval.run_id,
          approval.logical_action_id,
          approval.decision_status,
          approval.execution_status,
          statusLabel(approval.decision_status),
          statusLabel(approval.execution_status),
          approval.failure_code ?? "",
        ].some((value) => value.toLocaleLowerCase(locale).includes(normalizedSearch)),
      )
    : approvals;
  const batchRows = filteredApprovals.filter(row =>
    selected.includes(row.id) && row.decision_status === "PENDING" &&
    !(row.expires_at && Date.parse(row.expires_at) <= clockNowMs),
  );
  const canBatch = search === deferredSearch && batchRows.length >= 2 && batchRows.length === selected.length &&
    batchRows.every(row => sameApprovalRound(batchRows[0], row)) && !decisionState && !cannotDecide;
  const zh = locale === "zh-CN";

  return (
    <div className="page operations-page operations-approvals">
      <CatalogPageHeader
        title={t("approvals.title")}
        actions={
          <Link className="button button-ghost" href="/runs?status=NEEDS_ATTENTION">
            {t("dashboard.ops.needsAttention")}
          </Link>
        }
      />

      <div className="approval-desk">
        <aside className="approval-preference">
          <PersonalApprovalPreference key={`${workspaceId}:${sessionId}`} />
        </aside>
        <Panel
          ariaLabel={t("approvals.inboxTitle")}
          title={t("approvals.inboxTitle")}
          actions={
            <>
              <button type="button" className="button button-ghost" onClick={() => void refresh()} disabled={loading}>
                {t("common.refresh")}
              </button>
            </>
          }
        >
          <div className="tab-strip operations-segment" role="group" aria-label={t("approvals.inboxTitle")}>
            <button
              type="button"
              aria-pressed={decisionTab === "PENDING"}
              onClick={() => switchDecisionTab("PENDING")}
            >
              {t("approvals.tabPending")}
            </button>
            <button
              type="button"
              aria-pressed={decisionTab === "ALL"}
              onClick={() => switchDecisionTab("ALL")}
            >
              {t("approvals.tabAll")}
            </button>
          </div>
          <dl className="approval-overview" data-view={decisionTab} aria-label={copy.summary}>
            <div>
              <dt>{decisionTab === "PENDING" ? copy.pendingTotal : copy.allTotal}</dt>
              <dd className="approval-overview-number">{total === null ? "—" : formatCount(total)}</dd>
            </div>
            <div>
              <dt>{copy.loadedHere}</dt>
              <dd>
                <span className="approval-overview-number">{loaded ? formatCount(approvals.length) : "—"}</span>
                {loaded && decisionTab === "ALL" && (
                  <div className="approval-decision-counts">
                    <StatusBadge status="PENDING" label={t("approvals.counts.pending", { count: counts.pending })} />
                    <StatusBadge status="APPROVED" label={t("approvals.counts.approved", { count: counts.approved })} />
                    <StatusBadge status="DENIED" label={t("approvals.counts.denied", { count: counts.denied })} />
                    <StatusBadge status="EXPIRED" label={t("approvals.counts.expired", { count: counts.expired })} />
                  </div>
                )}
              </dd>
            </div>
            {decisionTab === "ALL" && (
              <div>
                <dt>{copy.needsAttention}</dt>
                <dd className="approval-overview-number" data-attention={counts.needsAttention > 0 || undefined}>
                  {loaded ? formatCount(counts.needsAttention) : "—"}
                </dd>
              </div>
            )}
          </dl>

          {approvals.length > 0 && (
            <CatalogToolbar
              searchLabel={copy.searchLabel}
              searchPlaceholder={copy.searchPlaceholder}
              searchValue={search}
              onSearchChange={setSearch}
              resultLabel={copy.result(filteredApprovals.length, approvals.length)}
              clearLabel={copy.clearSearch}
            />
          )}

          {error && (
            <ErrorState
              code={error.code}
              message={error.message || t("errors.loadApprovals")}
              hint={hint ? t(hint) : undefined}
              onRetry={() => void refresh()}
            />
          )}
          {loading && approvals.length === 0 && !error && <LoadingState />}
          {loaded && approvals.length === 0 && !error && (
            <EmptyState title={t("approvals.empty")} hint={t("approvals.emptyHint")} />
          )}

          {approvals.length > 0 && filteredApprovals.length === 0 && (
            <CatalogEmptyNotice title={copy.noMatch} hint={copy.noMatchHint} />
          )}

          {!cannotDecide && selected.length > 0 && (
            <div className="approval-actions">
              <span role="status">
                {zh ? `已选 ${batchRows.length} 条 · 请选择同一运行、同一轮次的待审批动作，包含当前等待的动作。`
                    : `${batchRows.length} selected · Include the waiting action and select pending actions from one run and round.`}
              </span>
              <button type="button" className="button button-primary" disabled={!canBatch || batchRows.some(approvalBlock)}
                onClick={() => void decide(batchRows[0].id, "approve", undefined, batchRows)}>
                {zh ? "同意所选" : "Approve selected"}
              </button>
              <input value={batchReason} maxLength={500} disabled={!!decisionState}
                aria-label={t("approvals.denyReasonTitle")} placeholder={t("approvals.denyReasonPlaceholder")}
                onChange={event => setBatchReason(event.target.value)} />
              <button type="button" className="button button-danger" disabled={!canBatch || !batchReason.trim()}
                onClick={() => void decide(batchRows[0].id, "deny", batchReason.trim(), batchRows)}>
                {zh ? "拒绝所选" : "Deny selected"}
              </button>
              <button type="button" className="button button-ghost" disabled={!!decisionState}
                onClick={() => { setSelected([]); setBatchReason(""); }}>
                {t("common.cancel")}
              </button>
            </div>
          )}
          <div className="approval-list">
            {filteredApprovals.map((approval) => {
              const deciding = decisionState?.approvalId === approval.id ? decisionState.decision : null;
              const cardError = decisionError?.approvalId === approval.id ? decisionError.error : null;
              const execution = statusLabel(approval.execution_status);
              const safeMessage = approval.safe_failure_message?.trim();
              const explanation = approval.failure_code
                ? safeMessage && safeMessage !== approval.failure_code
                  ? safeMessage
                  : errorText(approval.failure_code, "")
                : null;
              const decidedAt = approval.decided_at ? formatDateTime(approval.decided_at) : "—";
              const expiresAtMs = approval.expires_at ? Date.parse(approval.expires_at) : Number.NaN;
              const expiryElapsed = approval.decision_status === "PENDING" &&
                Number.isFinite(expiresAtMs) &&
                expiresAtMs + EXPIRY_CLOCK_TOLERANCE_MS <= clockNowMs;
              /** Inside five minutes the countdown turns warning-colored so an
               * operator scanning the inbox sees urgency without reading. */
              const expiringSoon = approval.decision_status === "PENDING" &&
                Number.isFinite(expiresAtMs) &&
                !expiryElapsed &&
                expiresAtMs - clockNowMs <= 5 * 60_000;
              return (
                <article className="approval-card" data-attention={approval.execution_status === "UNKNOWN_OUTCOME" || expiringSoon || expiryElapsed ? "true" : undefined} key={approval.id}>
                  <div className="approval-header">
                    <div>
                      <h3 style={{ overflowWrap: "anywhere" }}>{toolLabel(approval.tool_identity)}</h3>
                      {approval.created_at && (
                        <p className="approval-state-meta">
                          {copy.requestTime} <time dateTime={approval.created_at}>{formatDateTime(approval.created_at)}</time>
                        </p>
                      )}
                    </div>
                    <Link href={`/runs/${encodeURIComponent(approval.run_id)}`}
                      aria-label={approval.created_at
                        ? `${copy.openRun}, ${toolLabel(approval.tool_identity)}, ${formatDateTime(approval.created_at)}`
                        : `${copy.openRun}, ${toolLabel(approval.tool_identity)}`}>
                      {copy.openRun}
                    </Link>
                  </div>

                  <div className="approval-split">
                    <div className="approval-state-block">
                      <h4 className="approval-state-label">{t("approvals.card.decision")}</h4>
                      <StatusBadge status={approval.decision_status} />
                      {approvalBlock(approval) && <span className="approval-state-meta">{approvalBlock(approval)}</span>}
                      {voteProgress(approval, zh) && (
                        <span className="approval-state-meta" role="status">{voteProgress(approval, zh)}</span>
                      )}
                      {approval.decision_source === "DELEGATED" && (
                        <span className="approval-state-meta">{t("approvalPreference.delegated")}</span>
                      )}
                      {(approval.routing_reason === "SENSITIVE_OPERATION" || approval.routing_reason === "DENIAL_LIMIT_REACHED" ||
                        approval.routing_reason === "IDENTITY_CEILING" || approval.routing_reason === "ABOVE_LEVEL") && (
                        <span className="approval-state-meta">{t(`approvalPreference.${approval.routing_reason}`)}</span>
                      )}
                      {approval.decided_at && <span className="approval-state-meta">
                        {t("approvals.card.decidedAt", { time: decidedAt })}
                      </span>}
                      {approval.decision_status === "PENDING" && Number.isFinite(expiresAtMs) && (
                        <span
                          className={`approval-state-meta${expiringSoon ? " approval-state-expiring" : ""}`}
                          aria-live="off"
                          title={t("approvals.card.expiryClockHint")}
                        >
                          {expiryElapsed
                            ? t("approvals.card.expiryElapsed")
                            : t("approvals.card.expiresIn", {
                                duration: formatDurationMs(Math.max(0, expiresAtMs - clockNowMs)),
                              })}
                        </span>
                      )}
                    </div>
                    <div className="approval-state-block">
                      <h4 className="approval-state-label">{t("approvals.card.execution")}</h4>
                      <StatusBadge status={approval.execution_status} />
                      {approval.execution_status === "UNKNOWN_OUTCOME" && (
                        <span className="approval-state-meta">{t("approvals.card.unknownWarning")}</span>
                      )}
                      {approval.executed_at && <span className="approval-state-meta">
                        {t("approvals.card.executed", {
                          time: formatDateTime(approval.executed_at),
                        })}
                      </span>}
                      {approval.execution_attempt_count > 0 && (
                        <span className="approval-state-meta">
                          {t("approvals.card.attempts", { count: approval.execution_attempt_count })}
                        </span>
                      )}
                    </div>
                  </div>

                  {approval.execution_status === "UNKNOWN_OUTCOME" && (
                    <ReconcileApproval approval={approval} onReconciled={() => void refresh()} />
                  )}

                  {lastDecisionId === approval.id && approval.decision_status !== "PENDING" && (
                    <p className="inline-notice" role="status">
                      {t("approvals.card.decisionSaved")} {" "}
                      <Link href={`/runs/${encodeURIComponent(approval.run_id)}`}>
                        {t("approvals.card.returnToRun")}
                      </Link>
                    </p>
                  )}

                  {explanation && explanation !== execution && <p className="state-hint">{explanation}</p>}

                  <TechnicalDetails value={{
                    approval_id: approval.id,
                    tool_identity: approval.tool_identity,
                    run_id: approval.run_id,
                    logical_action_id: approval.logical_action_id,
                    decided_by: approval.decided_by ?? undefined,
                    failure_code: approval.failure_code ?? undefined,
                  }} />
                  {Object.keys(approval.canonical_arguments ?? {}).length > 0 && (
                    <TechnicalDetails
                      summary={t("approvals.card.technicalArguments")}
                      value={approval.canonical_arguments}
                    />
                  )}

                  {approval.decision_status === "PENDING" ? (
                    <div className="approval-actions">
                      {!cannotDecide && approval.proposal_round != null &&
                        (selected.includes(approval.id) || filteredApprovals.some(other =>
                          other.id !== approval.id && sameApprovalRound(approval, other))) && (
                        <label className="checkbox-label">
                          <input type="checkbox" checked={selected.includes(approval.id)}
                            disabled={!!decisionState || (!selected.includes(approval.id) &&
                              (expiryElapsed || selected.length >= 50 ||
                                (!!batchRows.length && !sameApprovalRound(batchRows[0], approval))))}
                            onChange={event => {
                              setDenyPromptId(null);
                              setBatchReason("");
                              setSelected(event.target.checked ? [...selected, approval.id] :
                                selected.filter(id => id !== approval.id));
                            }} />
                          {zh ? `选择 · 第 ${approval.proposal_round} 轮` : `Select · Round ${approval.proposal_round}`}
                        </label>
                      )}
                      {cannotDecide && <p className="state-hint" role="note">{t("approvals.noPermissionHint")}</p>}
                      {denyPromptId === approval.id ? (
                        <div className="inline-confirm" role="alertdialog" aria-label={t("approvals.denyReasonTitle")}>
                          <p className="state-title">{t("approvals.denyReasonTitle")}</p>
                          <textarea
                            autoFocus
                            value={denyReason}
                            onChange={(event) => setDenyReason(event.target.value)}
                            placeholder={t("approvals.denyReasonPlaceholder")}
                            rows={3}
                            maxLength={500}
                            aria-label={t("approvals.denyReasonTitle")}
                          />
                          <p className="state-hint">{t("approvals.denyReasonHint")}</p>
                          <div className="inline-confirm-actions">
                            <button
                              type="button"
                              className="button button-danger"
                              disabled={!!decisionState || cannotDecide || expiryElapsed || denyReason.trim().length === 0}
                              onClick={() => {
                                const reason = denyReason.trim();
                                setDenyPromptId(null);
                                setDenyReason("");
                                void decide(approval.id, "deny", reason);
                              }}
                            >
                              {deciding === "deny" ? t("approvals.card.denying") : t("approvals.confirmDeny")}
                            </button>
                            <button
                              type="button"
                              className="button button-ghost"
                              onClick={() => {
                                setDenyPromptId(null);
                                setDenyReason("");
                              }}
                              disabled={deciding !== null}
                            >
                              {t("common.cancel")}
                            </button>
                          </div>
                        </div>
                      ) : (
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => {
                            setDenyPromptId(approval.id);
                            setDenyReason("");
                          }}
                          disabled={!!decisionState || selected.length > 0 || cannotDecide || expiryElapsed}
                          title={expiryElapsed ? t("approvals.card.expiryElapsed") : cannotDecide ? t("approvals.noPermissionHint") : undefined}
                        >
                          {deciding === "deny" ? t("approvals.card.denying") : t("approvals.card.deny")}
                        </button>
                      )}
                      <button
                        type="button"
                        className="button button-primary"
                        onClick={() => void decide(approval.id, "approve")}
                        disabled={!!approvalBlock(approval) || !!decisionState || selected.length > 0 || cannotDecide || expiryElapsed}
                        title={expiryElapsed ? t("approvals.card.expiryElapsed") : cannotDecide ? t("approvals.noPermissionHint") : undefined}
                      >
                        {deciding === "approve" ? t("approvals.card.approving") : t("approvals.card.approve")}
                      </button>
                      <InlineError error={cardError} fallback={t("errors.decideApproval")} />
                    </div>
                  ) : (
                    decisionError?.approvalId === approval.id && (
                      <div className="approval-actions">
                        <InlineError error={decisionError.error} fallback={t("errors.decideApproval")} />
                      </div>
                    )
                  )}
                </article>
              );
            })}
          </div>
          {loaded && !error && total !== null && approvals.length < total && (
            <div className="form-actions">
              <button type="button" className="button button-ghost" onClick={() => void loadMore()} disabled={loading}>
                {t("approvals.loadMore")}
              </button>
            </div>
          )}
        </Panel>
      </div>
    </div>
  );
}
