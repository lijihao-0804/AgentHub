"use client";

import WorkspaceAccessNotice from "@/components/apps/workspace-access-notice";
import InlineApprovalCard from "@/components/approvals/inline-approval-card";
import Link from "next/link";
import { useEffect, useRef, useState, type FormEvent } from "react";

import TechnicalDetails from "@/components/ui/technical-details";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState } from "@/components/ui/states";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceMutation, type WorkspaceQuery } from "@/hooks/use-workspace-data";
import { errorHintKey } from "@/lib/api/client";
import {
  type AgentEvent,
  cancelAgentRun,
  payloadString,
  progressLabel,
  streamThreadTurn,
} from "@/lib/api/agent-runtime";
import type { ThreadTurn } from "@/lib/api/threads";
import { supportTicketHref } from "@/lib/api/support-records";
import { useI18n } from "@/i18n/provider";
import { Markdown } from "@/components/ui/markdown";
import FeedbackPanel from "@/components/feedback/feedback-panel";
import { useAutoScroll } from "@/components/ui/use-auto-scroll";
import {
  createSubmissionState,
  draftForInput,
  markSubmissionFailed,
  markSubmissionRecovered,
  recoverOriginal,
  submissionForInput,
  type TurnSubmissionState,
  type TurnSubmission,
} from "@/components/apps/turn-submission";

const PENDING_STATUSES = new Set(["RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"]);
const TURN_POLL_MS = 2500;

function newSubmissionToken(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`;
}

/**
 * The conversation, for any application that has one.
 *
 * Two statuses get more than a badge. `WAITING_APPROVAL` is not an error and
 * not a hang: the run proposed a write, stopped at the policy gate, and is
 * waiting for a person — so the pane says so and points at the inbox.
 * `NEEDS_ATTENTION` is the honest end of a call that was dispatched but whose
 * outcome was never confirmed, and the worst thing the UI could do there is
 * invite a retry as if nothing had happened.
 */
export default function AppConversationPane({
  threadId,
  turns,
  onTurnCompleted,
}: {
  threadId: string;
  turns: WorkspaceQuery<ThreadTurn[]>;
  onTurnCompleted: () => void;
}) {
  const { t, locale, formatDateTime, errorText } = useI18n();
  const { workspaceId, accessToken, permissions, permissionsFailed, takeTaskDraft } = useFrontendSession();
  const cannotRun = !permissions?.includes("agent_run");
  const restrictedText = permissions === null
    ? t(permissionsFailed ? "appThread.accessUnavailable" : "appThread.accessChecking")
    : t("appThread.conversation.contentRestricted");
  const mutation = useWorkspaceMutation(`app-turns:${threadId}`);
  const submissionRef = useRef<TurnSubmissionState>(createSubmissionState());
  const [recoverySubmission, setRecoverySubmission] = useState<TurnSubmission | null>(null);
  const composerTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [draft, setDraft] = useState("");
  useEffect(() => {
    const initial = takeTaskDraft(threadId);
    if (initial) setDraft(initial);
  }, [takeTaskDraft, threadId]);
  // Auto-grow the composer textarea; reset when the draft clears.
  useEffect(() => {
    if (draft) return;
    const el = composerTextareaRef.current;
    if (el) el.style.height = "";
  }, [draft]);
  const [pendingInput, setPendingInput] = useState<string | null>(null);
  /** Live answer text from message.delta events, shown inside the pending bubble. */
  const [progress, setProgress] = useState<string | null>(null);
  const [streamText, setStreamText] = useState<string | null>(null);
  const [streamRunId, setStreamRunId] = useState<string | null>(null);
  const streamAbortRef = useRef<AbortController | null>(null);
  const stopRef = useRef<object | null>(null);
  const [stoppingRunId, setStoppingRunId] = useState<string | null>(null);
  const [cancelFeedback, setCancelFeedback] = useState<"requested" | "failed" | null>(null);
  const turnCount = turns.data?.length ?? 0;
  const { containerRef, onScroll, following, scrollToBottom } = useAutoScroll([
    streamText,
    turnCount,
  ]);

  // Another thread is another conversation: nothing in flight carries over.
  useEffect(() => {
    submissionRef.current = createSubmissionState();
    setRecoverySubmission(null);
    setProgress(null);
    setPendingInput(null);
    setStreamText(null);
    setStreamRunId(null);
    setStoppingRunId(null);
    setCancelFeedback(null);
    streamAbortRef.current = null;
    return () => {
      // Leave the backend run untouched, but stop this pane's stream so a
      // response from the previous thread cannot update the next conversation.
      stopRef.current = null;
      streamAbortRef.current?.abort();
      streamAbortRef.current = null;
    };
  }, [threadId]);

  const turnList = [...(turns.data ?? [])].sort((left, right) => left.sequence - right.sequence);
  const hasActiveRun = turnList.some(
    (turn) => PENDING_STATUSES.has(turn.status ?? "") && turn.agent_run_id,
  );

  // A brand-new conversation should be typeable immediately: focus the
  // composer once it has loaded with no turns.
  useEffect(() => {
    if (turns.loaded && turnList.length === 0) {
      composerTextareaRef.current?.focus();
    }
  }, [turns.loaded, turnList.length]);

  // A reload loses the original SSE request. Poll durable active states so a
  // waiting approval or cancellation also resolves without reopening the page.
  const reloadTurns = turns.reload;
  useEffect(() => {
    if (!hasActiveRun) return;
    const interval = window.setInterval(() => {
      if (!document.hidden) void reloadTurns();
    }, TURN_POLL_MS);
    return () => window.clearInterval(interval);
  }, [hasActiveRun, reloadTurns]);

  // The optimistic copy stays up until the reloaded list actually contains
  // the submitted turn (a just-submitted turn is always the list's last
  // entry). Clearing before the reload lands makes the message blink out
  // and back in for one reload round-trip.
  const lastTurnInput = turnList.length > 0 ? turnList[turnList.length - 1].user_input : null;
  const pendingVisible = pendingInput !== null && lastTurnInput !== pendingInput;
  useEffect(() => {
    if (pendingInput !== null && !mutation.pending && !pendingVisible) {
      setPendingInput(null);
      setStreamText(null);
    }
  }, [pendingInput, mutation.pending, pendingVisible]);

  function streamHandler(controller: AbortController) {
    // This state belongs to one stream. Sibling workers and tools finish independently.
    const active = new Map<string, string>();
    return (event: AgentEvent) => {
      if (streamAbortRef.current !== controller) return;
      const { type, payload } = event;
      if (type === "message.delta") {
        const delta = payloadString(payload, "delta");
        if (delta !== null) setStreamText(current => (current ?? "") + delta);
        if (!active.size) setProgress(null);
        return;
      }
      if (type === "run.started") setStreamRunId(event.run_id);
      if (type === "subagent.progress" || type === "tool.progress") {
        const label = progressLabel(event, locale === "zh-CN");
        const child = type === "subagent.progress";
        const id = payloadString(payload, child ? "delegation_id" : "tool_call_id");
        if (!id || !label) return;
        const key = child ? "child:" + id : "tool:" + id;
        if (!child || payload.status === "STARTED") active.set(key, label);
        else active.delete(key);
        setProgress([...active.values()].join(" · ") || label);
      } else if (type === "tool.completed" || type === "tool.failed") {
        const id = payloadString(payload, "tool_call_id");
        if (id) active.delete("tool:" + id);
        setProgress([...active.values()].join(" · ") || null);
      } else if (type === "run.completed" || type === "run.failed" || type === "run.cancelled") {
        active.clear();
        setProgress(null);
      }
    };
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = draft.trim();
    if (!text || mutation.pending || cannotRun || streamAbortRef.current) return;
    const submission = submissionForInput(
      submissionRef.current.draft,
      text,
      newSubmissionToken,
    );
    submissionRef.current = { ...submissionRef.current, draft: submission };
    await sendTurn(submission);
  }

  async function recoverUncertainSubmission() {
    if (!recoverySubmission || mutation.pending || cannotRun || streamAbortRef.current) return;
    // Recovery must not replace a different draft or allocate a fresh token.
    await sendTurn(recoverySubmission);
  }

  async function sendTurn(submission: TurnSubmission) {
    setCancelFeedback(null);
    setPendingInput(submission.input);
    setProgress(null);
    setStreamText("");
    setStreamRunId(null);
    const controller = new AbortController();
    streamAbortRef.current = controller;
    const result = await mutation.run((auth) =>
      streamThreadTurn(
        { workspaceId: auth.workspaceId, accessToken: auth.accessToken },
        {
          threadId,
          inputText: submission.input,
          clientToken: submission.token,
          signal: controller.signal,
          onStarted: (runId) => {
            if (streamAbortRef.current === controller) setStreamRunId(runId);
          },
          onEvent: streamHandler(controller),
        },
      ),
    );
    if (streamAbortRef.current !== controller) return;
    streamAbortRef.current = null;
    setProgress(null);
    setStreamRunId(null);
    if (!result || controller.signal.aborted) {
      // Never leave an unconfirmed partial answer or a stale Stop control.
      setPendingInput(null);
      setStreamText(null);
    }
    if (controller.signal.aborted || result) {
      if (controller.signal.aborted) mutation.clearError();
      const current = submissionRef.current;
      if (current.draft?.token === submission.token && draft.trim() === submission.input) setDraft("");
      submissionRef.current = markSubmissionRecovered(current, submission);
      setRecoverySubmission(recoverOriginal(submissionRef.current));
      // Stop refreshes the authoritative state in its own finally block.
      if (!controller.signal.aborted) {
        turns.reload();
        onTurnCompleted();
      }
      return;
    }
    // The write may have arrived. Keep the same id for manual recovery and
    // preserve the identity of any separately edited draft.
    const current = submissionRef.current;
    if (current.recovery?.token !== submission.token) {
      submissionRef.current = markSubmissionFailed(current, submission);
    }
    setRecoverySubmission(recoverOriginal(submissionRef.current));
    turns.reload();
  }

  async function stopGeneration(runId: string) {
    if (stopRef.current || cannotRun) return;
    const stop = {};
    stopRef.current = stop;
    const controller = streamRunId === runId ? streamAbortRef.current : null;
    setStoppingRunId(runId);
    setCancelFeedback(null);
    try {
      await cancelAgentRun({ workspaceId, accessToken }, runId);
      if (stopRef.current !== stop) return;
      setCancelFeedback("requested");
      if (controller && streamAbortRef.current === controller) controller.abort();
    } catch {
      if (stopRef.current === stop) setCancelFeedback("failed");
    } finally {
      if (stopRef.current === stop) {
        stopRef.current = null;
        setStoppingRunId(null);
        turns.reload();
        onTurnCompleted();
      }
    }
  }

  return (
    <section className="thread-chat" aria-label={t("appThread.conversation.paneTitle")}>
      <div className="thread-turns" ref={containerRef} onScroll={onScroll}>
        {turns.error && (
          <ErrorState
            code={turns.error.code}
            message={turns.error.message || t("errors.loadTurns")}
            hint={errorHintKey(turns.error) ? t(errorHintKey(turns.error)!) : undefined}
            onRetry={turns.reload}
          />
        )}
        {turns.loading && turnList.length === 0 && !turns.error && <LoadingState />}
        {turns.loaded && !turns.error && turnList.length === 0 && pendingInput === null && (
          <EmptyState
            title={t("appThread.conversation.empty")}
            hint={t("appThread.conversation.emptyHint")}
          />
        )}

        <ol className="conversation-list">
          {turnList.map((turn) => {
            const pending = turn.status === null || PENDING_STATUSES.has(turn.status);
            const contentRestricted = cannotRun || turn.user_input === null;
            return (
              <li className="conversation-turn" key={turn.id}>
                <div className="conversation-message conversation-message-user">
                  <p className="conversation-role">{t("appThread.conversation.user")}</p>
                  <p className="conversation-text">
                    {contentRestricted ? restrictedText : turn.user_input}
                  </p>
                  <p className="conversation-meta">{formatDateTime(turn.created_at)}</p>
                </div>
                <div className="conversation-message conversation-message-agent">
                  <div className="conversation-role-line">
                    <p className="conversation-role">{t("appThread.conversation.agent")}</p>
                    {turn.status && <StatusBadge status={turn.status} />}
                  </div>
                  {pending ? (
                    <p className="conversation-text conversation-pending">
                      {t("appThread.conversation.pending")}
                    </p>
                  ) : (
                    <div className="conversation-text">
                      {contentRestricted ? (
                        restrictedText
                      ) : turn.final_output ? (
                        <Markdown text={turn.final_output} />
                      ) : (
                        t("appThread.conversation.noOutput")
                      )}
                    </div>
                  )}

                  {turn.ticket_requests && (turn.ticket_requests.length > 0 || !pending) && (
                    <div className="conversation-meta" aria-label={t("appThread.conversation.ticketRequests")}>
                      {turn.ticket_requests.length === 0 ? t("appThread.conversation.noTicketRequest") : (
                        <>
                          <strong>{t("appThread.conversation.ticketRequests")}</strong>
                          <ul>
                            {turn.ticket_requests.map((receipt) => (
                              <li key={receipt.approval_id}>
                                {t("appThread.conversation.ticketDecision")} <StatusBadge status={receipt.decision_status} />
                                {" · "}{t("appThread.conversation.ticketExecution")} <StatusBadge status={receipt.execution_status} />
                                {permissions?.includes("support_records_read") && receipt.execution_status === "SUCCEEDED" && receipt.ticket_id && receipt.ticket_ref && (
                                  <>{" · "}<Link href={supportTicketHref(receipt.ticket_id)}>{t("support.records.viewTicket", { ref: receipt.ticket_ref })}</Link></>
                                )}
                              </li>
                            ))}
                          </ul>
                        </>
                      )}
                    </div>
                  )}
                  {turn.status === "WAITING_APPROVAL" && turn.agent_run_id && (
                    <InlineApprovalCard
                      runId={turn.agent_run_id}
                      refreshKey={`${turn.status}:${turn.ticket_requests?.length ?? 0}:${turns.loading ? 1 : 0}:${turns.data?.length ?? 0}`}
                      onDecided={() => {
                        turns.reload();
                      }}
                    />
                  )}
                  {turn.status === "NEEDS_ATTENTION" && (
                    <div className="state-block state-inline">
                      <p className="state-title">{t("appThread.conversation.needsAttention")}</p>
                      <p className="state-hint">{t("appThread.conversation.needsAttentionHint")}</p>
                    </div>
                  )}

                  {turn.agent_run_id && turn.status && !PENDING_STATUSES.has(turn.status) && <FeedbackPanel runId={turn.agent_run_id} turnId={turn.id} />}
                  {turn.failure_code && (
                    <div className="conversation-meta diagnostic-note">
                      {turn.status !== "NEEDS_ATTENTION" && <p>{errorText(turn.failure_code, t("appThread.conversation.failure"))}</p>}
                      <TechnicalDetails value={{ failure_code: turn.failure_code }} />
                    </div>
                  )}
                  {/*
                    The chat view never replaces the engineering view: every
                    answer keeps a way into the run that produced it.
                  */}
                  {turn.agent_run_id ? (
                    <p className="conversation-run">
                      <Link className="button button-ghost" href={`/runs/${encodeURIComponent(turn.agent_run_id)}`}>
                        {t("appThread.conversation.viewRun")}
                      </Link>
                      {turn.status === "RUNNING" && (
                        <button
                          type="button"
                          className="button button-ghost"
                          onClick={() => void stopGeneration(turn.agent_run_id!)}
                          disabled={cannotRun || stoppingRunId === turn.agent_run_id}
                        >
                          {stoppingRunId === turn.agent_run_id
                            ? t("appThread.conversation.stopping")
                            : t("appThread.conversation.stop")}
                        </button>
                      )}
                    </p>
                  ) : (
                    <p className="conversation-meta">{t("appThread.conversation.noRun")}</p>
                  )}
                </div>
              </li>
            );
          })}

          {pendingVisible && (
            <li className="conversation-turn" key="pending">
              <div className="conversation-message conversation-message-user">
                <p className="conversation-role">{t("appThread.conversation.user")}</p>
                <p className="conversation-text">{pendingInput}</p>
              </div>
              <div className="conversation-message conversation-message-agent">
                <p className="conversation-role">{t("appThread.conversation.agent")}</p>
                {streamText ? (
                  <div className="conversation-text">
                    <Markdown text={streamText} />
                  </div>
                ) : (
                  <p className="conversation-text conversation-pending">
                    {t("appThread.conversation.pending")}
                  </p>
                )}
                <p className="conversation-meta">{progress ?? t("appThread.conversation.pendingHint")}</p>
                {streamRunId && (
                  <button
                    type="button"
                    className="button button-ghost"
                    onClick={() => void stopGeneration(streamRunId)}
                    disabled={cannotRun || stoppingRunId === streamRunId}
                  >
                    {stoppingRunId === streamRunId
                      ? t("appThread.conversation.stopping")
                      : t("appThread.conversation.stop")}
                  </button>
                )}
              </div>
            </li>
          )}
        </ol>
        {!following && (
          <div className="jump-bottom-row">
            <button type="button" className="button button-ghost" onClick={scrollToBottom}>
              {t("appThread.conversation.backToBottom")}
            </button>
          </div>
        )}
      </div>

      <form className="conversation-composer" onSubmit={submit} noValidate>
        {cannotRun && (
          <WorkspaceAccessNotice denied="appThread.conversation.readOnlyHint" />
        )}
        <label className="conversation-input">
          <span className="sr-only">{t("appThread.conversation.composerLabel")}</span>
          <textarea
            name="message"
            autoComplete="off"
            rows={3}
            value={draft}
            onChange={(event) => {
              setDraft(event.target.value);
              const el = event.currentTarget;
              el.style.height = "auto";
              el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
              if (!mutation.pending && submissionRef.current.draft) {
                submissionRef.current = draftForInput(
                  submissionRef.current,
                  event.target.value,
                  newSubmissionToken,
                );
                setRecoverySubmission(recoverOriginal(submissionRef.current));
              }
            }}
            ref={composerTextareaRef}
            onKeyDown={(event) => {
              // Enter sends, Shift+Enter breaks the line, and a composition
              // Enter (IME candidate confirmation) never submits.
              if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
              event.preventDefault();
              if (!mutation.pending && !cannotRun && draft.trim()) {
                event.currentTarget.form?.requestSubmit();
              }
            }}
            placeholder={t("appThread.conversation.composerPlaceholder")}
            maxLength={32000}
            disabled={mutation.pending || cannotRun}
          />
        </label>
        <InlineError error={mutation.error} fallback={t("errors.requestFailed")} />
        {cancelFeedback && (
          <p className="inline-notice" role="status">
            {cancelFeedback === "requested"
              ? t("appThread.conversation.cancelRequested")
              : t("appThread.conversation.cancelFailed")}
          </p>
        )}
        {mutation.error && <p className="state-hint">{t("appThread.conversation.retryHint")}</p>}
        {recoverySubmission && (
          <div className="inline-notice" role="status">
            <p>{t("appThread.conversation.uncertainOutcomeHint")}</p>
            <button
              type="button"
              className="button button-ghost"
              onClick={() => void recoverUncertainSubmission()}
              disabled={mutation.pending || cannotRun}
            >
              {t("appThread.conversation.recoverUncertain")}
            </button>
          </div>
        )}
        <div className="form-actions">
          <span className="composer-hint">{locale === "zh-CN" ? "Enter 发送，Shift + Enter 换行" : "Enter to send, Shift + Enter for a new line"}</span>
          <button
            type="submit"
            className="button button-primary"
            disabled={
              mutation.pending ||
              cannotRun ||
              !draft.trim()
            }
          >
            {mutation.pending
              ? t("appThread.conversation.sending")
              : t("appThread.conversation.send")}
          </button>
        </div>
      </form>
    </section>
  );
}
