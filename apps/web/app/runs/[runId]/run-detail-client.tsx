"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import StatusBadge from "@/components/ui/status-badge";
import { statusTone, type StatusTone } from "@/components/ui/badge-tones";
import Breadcrumbs from "@/components/layout/breadcrumbs";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import AddRunToDatasetPanel from "@/components/evaluation/add-run-to-dataset-panel";
import FeedbackPanel from "@/components/feedback/feedback-panel";
import ToolEvidencePanel from "@/components/runs/tool-evidence-panel";
import { ApiError, errorHintKey, type AuthInput } from "@/lib/api/client";
import { createAgentRun, getAgentRun, type AgentRun } from "@/lib/api/agent-runtime";
import { getRunDetail, getRunTimeline, RunDetail, RunTimelineEntry } from "@/lib/api/runs";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";

/** Poll cadence for a run that has not reached a terminal state. */
const RUN_DETAIL_POLL_MS = 4000;
const TERMINAL_RUN_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED"]);

/**
 * Threads are read on the page of the application they belong to. A kind
 * without a page (or an unknown kind) has nowhere to link to.
 */
function threadPath(kind: string | null | undefined, threadId: string): string | null {
  switch (kind) {
    case "research":
      return `/research/${encodeURIComponent(threadId)}`;
    case "incident":
      return `/incidents/${encodeURIComponent(threadId)}`;
    case "analysis":
      return `/analytics/${encodeURIComponent(threadId)}`;
    case "support":
      return `/support/${encodeURIComponent(threadId)}`;
    default:
      return null;
  }
}

function timelineTone(entry: RunTimelineEntry): StatusTone {
  if (entry.status === "UNKNOWN_OUTCOME") return "attention";
  return statusTone(entry.status);
}

function shortId(value: string): string {
  return `${value.slice(0, 8)}…`;
}

type RunView = { detail: RunDetail; timeline: RunTimelineEntry[] };

function numberOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

type ThreadContextFacts = {
  turns_available: number | null;
  turns_included: number | null;
  turns_dropped_by_window: number | null;
  max_turns: number | null;
};

function threadContext(entry: RunTimelineEntry): ThreadContextFacts | null {
  const raw = entry.metadata.thread_context;
  if (typeof raw !== "object" || raw === null) return null;
  const record = raw as Record<string, unknown>;
  return {
    turns_available: numberOrNull(record.turns_available),
    turns_included: numberOrNull(record.turns_included),
    turns_dropped_by_window: numberOrNull(record.turns_dropped_by_window),
    max_turns: numberOrNull(record.max_turns),
  };
}

type ContextFacts = {
  contextLimit: number | null;
  reservedOutput: number | null;
  estimatedBefore: number | null;
  estimatedAfter: number | null;
  droppedExchanges: number;
  truncated: boolean;
  history: ThreadContextFacts | null;
  sawAdmission: boolean;
};

/**
 * The context story is spread across two step kinds: PREPARE knows how much
 * thread history was replayed, and each MODEL step knows what the budget then
 * did with it. Reading only one of them would answer half the question.
 *
 * The admission numbers are taken from the widest round rather than the last:
 * a run that trimmed on round three and not on round four did trim, and saying
 * otherwise would hide exactly the event a reader came here to find.
 */
function contextFacts(timeline: RunTimelineEntry[]): ContextFacts {
  const facts: ContextFacts = {
    contextLimit: null,
    reservedOutput: null,
    estimatedBefore: null,
    estimatedAfter: null,
    droppedExchanges: 0,
    truncated: false,
    history: null,
    sawAdmission: false,
  };
  for (const entry of timeline) {
    const history = threadContext(entry);
    if (history) facts.history = history;
    const limit = numberOrNull(entry.metadata.context_limit);
    if (limit === null) continue;
    facts.sawAdmission = true;
    facts.contextLimit = Math.max(facts.contextLimit ?? 0, limit);
    const reserved = numberOrNull(entry.metadata.reserved_output);
    if (reserved !== null) facts.reservedOutput = Math.max(facts.reservedOutput ?? 0, reserved);
    const before = numberOrNull(entry.metadata.estimated_input_before);
    if (before !== null) facts.estimatedBefore = Math.max(facts.estimatedBefore ?? 0, before);
    const after = numberOrNull(entry.metadata.estimated_input_after);
    if (after !== null) facts.estimatedAfter = Math.max(facts.estimatedAfter ?? 0, after);
    const dropped = numberOrNull(entry.metadata.dropped_exchange_count);
    if (dropped !== null) facts.droppedExchanges = Math.max(facts.droppedExchanges, dropped);
    if (entry.metadata.truncated === true) facts.truncated = true;
  }
  return facts;
}

export default function RunDetailClient({ runId }: { runId: string }) {
  const {
    t,
    locale,
    statusLabel,
    failureCategoryLabel,
    timelineKindLabel,
    formatDateTime,
    formatCount,
    formatDurationMs,
    formatCurrencyAmount,
  } = useI18n();
  const { workspaceId, connected, sessionId } = useFrontendSession();
  const [replay, setReplay] = useState<AgentRun | null>(null);
  const [addToEvaluationOpen, setAddToEvaluationOpen] = useState(false);
  const [timelineFilter, setTimelineFilter] = useState<string>("ALL");
  const replayMutation = useWorkspaceMutation(`run-replay:${workspaceId}:${runId}`);
  // Two-step replay: the first click states the side effect, the second runs it.
  const [replayConfirmOpen, setReplayConfirmOpen] = useState(false);

  /**
   * Detail and timeline load as one resource so they always belong to the
   * same request generation: a detail from one workspace can never be
   * shown beside a timeline from another.
   */
  const load = useCallback(
    async (auth: AuthInput): Promise<RunView> => {
      const [detail, timelineResponse] = await Promise.all([
        getRunDetail(auth.workspaceId, runId, auth.accessToken),
        getRunTimeline(auth.workspaceId, runId, auth.accessToken),
      ]);
      return { detail, timeline: timelineResponse.items };
    },
    [runId],
  );
  const view = useWorkspaceData<RunView>(load, `run-detail:${workspaceId}:${runId}`);
  const run = view.data?.detail ?? null;
  const timeline = view.data?.timeline ?? [];
  const context = contextFacts(timeline);
  const error = view.error;
  const reloadView = view.reload;

  // Runs in flight change without any local action: poll while the run has
  // not reached a terminal state and the tab is visible, exactly like the
  // evaluation run pages do.
  const runActive = run !== null && !TERMINAL_RUN_STATUSES.has(run.status);
  useEffect(() => {
    if (!connected || !runActive) return;
    const interval = window.setInterval(() => {
      if (!document.hidden) reloadView();
    }, RUN_DETAIL_POLL_MS);
    return () => window.clearInterval(interval);
  }, [connected, runActive, reloadView]);

  // Copy feedback state; the timer is cleaned up so it cannot fire after
  // the component is gone.
  const [copiedId, setCopiedId] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const copyTimerRef = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    },
    [],
  );
  const copyRunId = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(runId);
      setCopiedId(true);
      copyTimerRef.current = window.setTimeout(() => setCopiedId(false), 1500);
    } catch {
      // Clipboard unavailable (permissions/insecure context): say so instead
      // of failing silently — the user pressed a button and nothing happened.
      setCopyFailed(true);
      copyTimerRef.current = window.setTimeout(() => setCopyFailed(false), 1500);
    }
  }, [runId]);

  // A replay belongs to the workspace session that created it; switching
  // workspaces or runs must not leave a stale replay pointer on screen.
  useEffect(() => {
    setReplay(null);
    setAddToEvaluationOpen(false);
  }, [sessionId, runId]);

  /**
   * Replay reads the authoritative runtime record first: the
   * observability projection carries no input text, and the input must be
   * the one the backend actually stored, not a reconstruction.
   */
  const handleReplay = useCallback(async () => {
    await replayMutation.run(
      async (auth) => {
        const source = await getAgentRun(auth, runId);
        if (source.input_text === null) {
          // A reader without `agent_run` sees the run but not its prompt, and
          // a replay without the original input would be a different run
          // wearing the same name. Refusing is the honest outcome.
          throw new ApiError("PERMISSION_DENIED", t("run.replay.inputWithheld"), 403);
        }
        return createAgentRun(auth, {
          agentVersionId: source.agent_version_id,
          inputText: source.input_text,
        });
      },
      (created) => setReplay(created),
    );
  }, [replayMutation, runId, t]);

  // A missing run is a normal outcome, not a failure to report as one.
  // With a single guarded load, `loaded` implies data, so not-found can
  // only arrive as the backend's 404.
  const notFound = error?.status === 404;
  const hint = error ? errorHintKey(error) : null;

  if (!connected) {
    return (
      <div className="page operations-page">
        <header className="page-header">
          <h1>
            {t("run.title")} <code title={runId}>{shortId(runId)}</code>
          </h1>
        </header>
        <SessionRequired contextKey="session.context.run" />
      </div>
    );
  }

  function entrySubtitle(entry: RunTimelineEntry): string | null {
    const meta = entry.metadata;
    switch (entry.kind) {
      case "APPROVAL_DECISION": {
        const decision = typeof meta.decision_status === "string" ? meta.decision_status : entry.status;
        return t("timeline.subtitle.decision", { value: statusLabel(decision) });
      }
      case "ACTION_EXECUTION": {
        const execution = typeof meta.execution_status === "string" ? meta.execution_status : entry.status;
        return execution === "UNKNOWN_OUTCOME"
          ? t("timeline.subtitle.executionUnknown")
          : t("timeline.subtitle.execution", { value: statusLabel(execution) });
      }
      case "APPROVAL_WAIT": {
        const tool = typeof meta.tool_identity === "string" ? meta.tool_identity : null;
        return tool ? t("timeline.subtitle.waitingFor", { tool }) : t("timeline.subtitle.waitingGeneric");
      }
      case "TOOL":
      case "RETRIEVAL": {
        const identities = Array.isArray(meta.tool_identities)
          ? meta.tool_identities.filter((v): v is string => typeof v === "string")
          : [];
        const single = typeof meta.tool_identity === "string" ? meta.tool_identity : identities[0];
        return single ?? null;
      }
      case "RUN_STARTED": {
        const versionId = typeof meta.agent_version_id === "string" ? meta.agent_version_id : null;
        return versionId ? t("timeline.subtitle.agentVersion", { id: shortId(versionId) }) : null;
      }
      case "PREPARE": {
        const history = threadContext(entry);
        if (!history || history.turns_included === null) return t("timeline.subtitle.historyNone");
        return t("timeline.subtitle.historyReplayed", {
          included: String(history.turns_included),
          available: String(history.turns_available ?? history.turns_included),
        });
      }
      case "MODEL": {
        const dropped = numberOrNull(meta.dropped_exchange_count) ?? 0;
        return dropped > 0 ? t("timeline.subtitle.contextTrimmed", { count: String(dropped) }) : null;
      }
      case "FAILURE":
        return entry.failure_code ? t("timeline.subtitle.failureCode", { code: entry.failure_code }) : null;
      default:
        return null;
    }
  }

  function entrySummary(entry: RunTimelineEntry): string | null {
    const meta = entry.metadata;
    const safeMessage = typeof meta.safe_failure_message === "string" ? meta.safe_failure_message : null;
    if (safeMessage) return safeMessage;
    if (entry.failure_code && entry.failure_category) {
      return `${failureCategoryLabel(entry.failure_category)}: ${entry.failure_code}`;
    }
    return null;
  }

  return (
    <div className="page operations-page run-detail-page">
      <Breadcrumbs items={[{ label: t("nav.runs"), href: "/runs" }, { label: shortId(runId) }]} />
      <header className="page-header">
        <h1>
          {t("run.title")} <code title={runId}>{shortId(runId)}</code>
        </h1>
      </header>

      {notFound && <EmptyState title={t("run.notFound")} hint={t("run.notFoundHint")} />}
      {error && !notFound && (
        <ErrorState
          code={error.code}
          message={error.message || t("errors.loadRunDetail")}
          hint={hint ? t(hint) : undefined}
          onRetry={view.reload}
        />
      )}
      {view.loading && !run && !error && <LoadingState />}

      {run && (
        <>
          <div className="run-overview-panel">
          <Panel ariaLabel={t("run.eyebrow")}>
            <div className="approval-header run-overview-header">
              <div className="run-overview-heading">
                <p className="eyebrow">{t("run.agentVersionEyebrow", { version: run.agent_version_number })}</p>
                <h2 className="run-overview-status"><StatusBadge status={run.status} /></h2>
                <p className="run-overview-id">
                  <span>{t("common.id")}</span>
                  <code title={runId}>{run.id}</code>
                </p>
              </div>
              <div className="approval-actions">
                {run.thread_id && threadPath(run.thread_kind, run.thread_id) && (
                  <Link className="button button-ghost" href={threadPath(run.thread_kind, run.thread_id)!}>
                    {t("run.openThread")}
                  </Link>
                )}
                {run.trace_url ? (
                  <a className="button button-ghost" href={run.trace_url} target="_blank" rel="noreferrer">
                    {t("run.openTrace")}
                  </a>
                ) : null}
                <button className="button button-ghost" type="button" onClick={() => void copyRunId()}>
                  {copiedId ? t("common.copied") : copyFailed ? t("run.copyFailed") : t("run.copyId")}
                </button>
                {run.status === "WAITING_APPROVAL" && (
                  <Link className="button button-ghost" href="/approvals">
                    {t("run.openApprovals")}
                  </Link>
                )}
                <Link
                  className="button button-ghost"
                  href={`/runs/compare?left=${encodeURIComponent(runId)}`}
                >
                  {t("run.compareEntry")}
                </Link>
                <button
                  className="button button-ghost"
                  type="button"
                  onClick={() => setAddToEvaluationOpen((current) => !current)}
                >
                  {t("run.addToEvaluation.button")}
                </button>
                {replayConfirmOpen ? (
                  <>
                    <button
                      className="button button-primary"
                      type="button"
                      disabled={replayMutation.pending}
                      onClick={() => {
                        setReplayConfirmOpen(false);
                        void handleReplay();
                      }}
                    >
                      {replayMutation.pending ? t("run.replay.running") : t("run.replay.confirm")}
                    </button>
                    <button
                      className="button button-ghost"
                      type="button"
                      disabled={replayMutation.pending}
                      onClick={() => setReplayConfirmOpen(false)}
                    >
                      {t("session.cancel")}
                    </button>
                  </>
                ) : (
                  <button
                    className="button button-primary"
                    type="button"
                    disabled={replayMutation.pending}
                    onClick={() => setReplayConfirmOpen(true)}
                  >
                    {t("run.replay.button")}
                  </button>
                )}
              </div>
            </div>
            {run.status === "WAITING_APPROVAL" && (
              <p className="run-state-callout run-state-callout-waiting">{t("run.waitingCallout")}</p>
            )}
            {run.status === "NEEDS_ATTENTION" && (
              <p className="run-state-callout run-state-callout-attention">{t("run.attentionCallout")}</p>
            )}
            {/* Stated before the confirming click: a replay really does execute again. */}
            {replayConfirmOpen && (
              <p className="run-state-callout run-state-callout-neutral">{t("run.replay.warning")}</p>
            )}
            <InlineError error={replayMutation.error} fallback={t("run.replay.failed")} />
            {replay && (
              <div className="inline-notice replay-notice">
                <p>
                  <strong>{t("run.replay.created")}</strong>
                </p>
                <p className="state-hint">
                  {t("run.replay.original")}: <code title={runId}>{shortId(runId)}</code>
                </p>
                <p className="state-hint">
                  {t("run.replay.replay")}: <code title={replay.id}>{shortId(replay.id)}</code>{" "}
                  <StatusBadge status={replay.status} />
                </p>
                {replay.status === "WAITING_APPROVAL" && (
                  <p className="state-hint">{t("run.replay.waitingApproval")}</p>
                )}
                <div className="approval-actions">
                  <Link
                    className="button button-ghost"
                    href={`/runs/compare?left=${encodeURIComponent(runId)}&right=${encodeURIComponent(replay.id)}`}
                  >
                    {t("run.replay.compare")}
                  </Link>
                  <Link className="button button-ghost" href={`/runs/${replay.id}`}>
                    {t("run.replay.open")}
                  </Link>
                </div>
              </div>
            )}
            <dl className="run-data-grid run-summary-grid">
              <div className="run-data-point">
                <dt>{t("run.facts.duration")}</dt>
                <dd>
                  <strong title={run.duration_ms === null ? undefined : `${run.duration_ms} ms`}>
                    {run.duration_ms === null ? "—" : formatDurationMs(run.duration_ms)}
                  </strong>
                </dd>
              </div>
              <div className="run-data-point run-data-point-tokens">
                <dt>{t("run.facts.tokens")}</dt>
                <dd>
                  <strong>{run.total_tokens === null ? "—" : formatCount(run.total_tokens)}</strong>
                  <span className="run-data-note">
                    {t("run.facts.tokensSplit", {
                      input: run.total_input_tokens === null ? "—" : formatCount(run.total_input_tokens),
                      output: run.total_output_tokens === null ? "—" : formatCount(run.total_output_tokens),
                      cached: run.total_cached_tokens === null ? "—" : formatCount(run.total_cached_tokens),
                    })}
                  </span>
                </dd>
              </div>
              <div className="run-data-point run-data-point-cost">
                <dt>{t("run.facts.cost")}</dt>
                <dd>
                  <strong
                    title={
                      run.total_cost_amount === null
                        ? undefined
                        : `${run.total_cost_amount} ${run.cost_currency ?? ""}`.trim()
                    }
                  >
                    {run.total_cost_amount === null
                      ? "—"
                      : formatCurrencyAmount(run.total_cost_amount, run.cost_currency)}
                  </strong>
                </dd>
              </div>
              <div className="run-data-point">
                <dt>{t("run.facts.modelSteps")}</dt>
                <dd><strong>{run.model_step_count}</strong></dd>
              </div>
              <div className="run-data-point">
                <dt>{t("run.facts.toolCalls")}</dt>
                <dd><strong>{run.tool_call_count}</strong></dd>
              </div>
              <div className="run-data-point run-data-point-failure">
                <dt>{t("run.facts.failure")}</dt>
                <dd>
                  {run.failure_code ? <code title={run.failure_code}>{run.failure_code}</code> : <strong>—</strong>}
                </dd>
              </div>
            </dl>
            {/* Zero counts carry no information: only approval states that
                actually happened get a chip, and an untouched run shows none. */}
            {run.approval_summary.pending +
              run.approval_summary.approved +
              run.approval_summary.denied +
              run.approval_summary.failed +
              run.approval_summary.unknown_outcome >
              0 && (
              <div className="approval-chips run-approval-summary">
                <span className="state-hint">{t("run.approvalsLabel")}</span>
                {run.approval_summary.pending > 0 && (
                  <StatusBadge status="PENDING" label={t("run.chips.pending", { count: run.approval_summary.pending })} />
                )}
                {run.approval_summary.approved > 0 && (
                  <StatusBadge status="APPROVED" label={t("run.chips.approved", { count: run.approval_summary.approved })} />
                )}
                {run.approval_summary.denied > 0 && (
                  <StatusBadge status="DENIED" label={t("run.chips.denied", { count: run.approval_summary.denied })} />
                )}
                {run.approval_summary.failed > 0 && (
                  <StatusBadge status="FAILED" label={t("run.chips.executionFailed", { count: run.approval_summary.failed })} />
                )}
                {run.approval_summary.unknown_outcome > 0 && (
                  <StatusBadge
                    status="UNKNOWN_OUTCOME"
                    label={t("run.chips.unknownOutcome", { count: run.approval_summary.unknown_outcome })}
                  />
                )}
              </div>
            )}
          </Panel>
          </div>

          <div className="run-support-panel">
            <AddRunToDatasetPanel
              runId={runId}
              open={addToEvaluationOpen}
              onClose={() => setAddToEvaluationOpen(false)}
            />
          </div>
          {(TERMINAL_RUN_STATUSES.has(run.status) || run.status === "NEEDS_ATTENTION") && (
            <div className="run-feedback-section">
              <FeedbackPanel runId={runId} />
            </div>
          )}
          <div className="run-evidence-section">
            <ToolEvidencePanel runId={runId} />
          </div>

          <div className="run-data-section run-context-section">
          <Panel title={t("run.context.title")} eyebrow={t("run.context.eyebrow")}>
            {!context.sawAdmission ? (
              <EmptyState title={t("run.context.empty")} hint={t("run.context.emptyHint")} />
            ) : (
              <>
                <dl className="run-data-grid run-context-grid">
                  <div className="run-data-point">
                    <dt>{t("run.context.contextLimit")}</dt>
                    <dd><strong>{context.contextLimit === null ? "—" : formatCount(context.contextLimit)}</strong></dd>
                  </div>
                  <div className="run-data-point">
                    <dt>{t("run.context.reservedOutput")}</dt>
                    <dd><strong>{context.reservedOutput === null ? "—" : formatCount(context.reservedOutput)}</strong></dd>
                  </div>
                  <div className="run-data-point">
                    <dt>{t("run.context.estimatedBefore")}</dt>
                    <dd><strong>{context.estimatedBefore === null ? "—" : formatCount(context.estimatedBefore)}</strong></dd>
                  </div>
                  <div className="run-data-point">
                    <dt>{t("run.context.estimatedAfter")}</dt>
                    <dd><strong>{context.estimatedAfter === null ? "—" : formatCount(context.estimatedAfter)}</strong></dd>
                  </div>
                  <div className="run-data-point">
                    <dt>{t("run.context.droppedExchanges")}</dt>
                    <dd><strong>{formatCount(context.droppedExchanges)}</strong></dd>
                  </div>
                  <div className="run-data-point" data-emphasis={context.truncated ? "attention" : undefined}>
                    <dt>{t("run.context.truncated")}</dt>
                    <dd>
                      <strong>
                        {context.truncated ? t("run.context.truncatedYes") : t("run.context.truncatedNo")}
                      </strong>
                    </dd>
                  </div>
                </dl>
                {context.truncated && <p className="run-inline-note">{t("run.context.trimmedNotice")}</p>}
                <h3 className="run-subsection-title">{t("run.context.historyTitle")}</h3>
                {context.history === null ? (
                  <p className="state-hint">{t("run.context.standalone")}</p>
                ) : (
                  <dl className="run-data-grid run-context-grid">
                    <div className="run-data-point">
                      <dt>{t("run.context.turnsAvailable")}</dt>
                      <dd>
                        <strong>
                          {context.history.turns_available === null
                            ? "—"
                            : formatCount(context.history.turns_available)}
                        </strong>
                      </dd>
                    </div>
                    <div className="run-data-point">
                      <dt>{t("run.context.turnsIncluded")}</dt>
                      <dd>
                        <strong>
                          {context.history.turns_included === null
                            ? "—"
                            : formatCount(context.history.turns_included)}
                        </strong>
                      </dd>
                    </div>
                    <div className="run-data-point">
                      <dt>{t("run.context.turnsDroppedByWindow")}</dt>
                      <dd>
                        <strong>
                          {context.history.turns_dropped_by_window === null
                            ? "—"
                            : formatCount(context.history.turns_dropped_by_window)}
                        </strong>
                      </dd>
                    </div>
                    <div className="run-data-point">
                      <dt>{t("run.context.maxTurns")}</dt>
                      <dd>
                        <strong>
                          {context.history.max_turns === null ? "—" : formatCount(context.history.max_turns)}
                        </strong>
                      </dd>
                    </div>
                  </dl>
                )}
              </>
            )}
          </Panel>
          </div>

          <div className="run-data-section run-timeline-section">
          <Panel title={t("timeline.title")} eyebrow={t("timeline.eyebrow")}>
            {timeline.length === 0 ? (
              <EmptyState title={t("timeline.empty")} />
            ) : (
              (() => {
                const kinds = Array.from(new Set(timeline.map((e) => e.kind)));
                const visibleTimeline =
                  timelineFilter === "ALL"
                    ? timeline
                    : timeline.filter((e) => e.kind === timelineFilter);
                return (
                  <>
                    {kinds.length > 1 && (
                      <div className="filter-pills run-timeline-filters" role="group">
                        <button
                          type="button"
                          className={`filter-pill${timelineFilter === "ALL" ? " is-active" : ""}`}
                          onClick={() => setTimelineFilter("ALL")}
                        >
                          {`${locale === "zh-CN" ? "全部" : "All"} (${timeline.length})`}
                        </button>
                        {kinds.map((kind) => (
                          <button
                            key={kind}
                            type="button"
                            className={`filter-pill${timelineFilter === kind ? " is-active" : ""}`}
                            onClick={() => setTimelineFilter(kind)}
                          >
                            {timelineKindLabel(kind)}
                          </button>
                        ))}
                      </div>
                    )}
                    <div className="timeline run-timeline">
                      {visibleTimeline.map((entry) => {
                        const tone = timelineTone(entry);
                        const subtitle = entrySubtitle(entry);
                        const summary = entrySummary(entry);
                        return (
                          <article
                            className="timeline-entry run-timeline-entry"
                            data-tone={tone}
                            data-kind={entry.kind}
                            key={`${entry.sequence}-${entry.kind}`}
                          >
                            <span className="timeline-marker" aria-hidden="true">
                              <span className="timeline-sequence">{entry.sequence}</span>
                              <span className={`timeline-dot tone-${tone}`} />
                            </span>
                            <div className="timeline-body run-timeline-body">
                              <div className="timeline-title run-timeline-title">
                                <strong>{timelineKindLabel(entry.kind)}</strong>
                                <StatusBadge status={entry.status} />
                                {entry.duration_ms !== null && (
                                  <span className="timeline-meta run-timeline-duration">
                                    {formatDurationMs(entry.duration_ms)}
                                  </span>
                                )}
                              </div>
                              {subtitle && <p className="timeline-summary">{subtitle}</p>}
                              {summary && (
                                <p className={`timeline-summary${entry.failure_code ? " timeline-summary-failure" : ""}`}>
                                  {summary}
                                </p>
                              )}
                              <p className="timeline-meta timeline-timestamp">{formatDateTime(entry.occurred_at)}</p>
                              {Object.keys(entry.metadata ?? {}).length > 0 && (
                                <div className="timeline-technical">
                                  <TechnicalDetails summary={t("run.technicalMetadata")} value={entry.metadata} />
                                </div>
                              )}
                            </div>
                          </article>
                        );
                      })}
                    </div>
                  </>
                );
              })()
            )}
          </Panel>
          </div>
        </>
      )}
    </div>
  );
}
