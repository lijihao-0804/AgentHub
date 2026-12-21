"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import StatusBadge from "@/components/ui/status-badge";
import Breadcrumbs from "@/components/layout/breadcrumbs";
import { EmptyState, ErrorState, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import TechnicalDetails, { KeyValues } from "@/components/ui/technical-details";
import { useApprovalVotes } from "@/hooks/use-approval-votes";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import { ApiError, errorHintKey, toApiError, type AuthInput } from "@/lib/api/client";
import { getAgentVersion, listAgentVersions, type AgentVersion } from "@/lib/api/agents";
import {
  cancelAgentRun,
  followAgentRun,
  getAgentRun,
  payloadNumber,
  payloadString,
  progressLabel,
  streamAgentRun,
  type AgentEvent,
  type AgentRun,
} from "@/lib/api/agent-runtime";
import { decideApproval, pendingRunApprovals, voteProgress, type Approval } from "@/lib/api/approvals";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

/**
 * Agent Playground.
 *
 * One submit is exactly one AgentRun — there is no chat session, thread
 * or message history here. Live execution is driven by the runtime
 * streaming contract; after any pause or terminal event the persisted
 * Run read back from `/agent-runs/{id}` is the authority. Full history
 * stays where it belongs, on the observability Run Detail page.
 */

/** How many times a dropped stream is rejoined before it is called a failure. */
const MAX_FOLLOW_ATTEMPTS = 3;
const RECONNECT_BACKOFF_MS = 500;

type ActivityEntry = {
  key: string;
  label: string;
  status?: string;
  meta: string[];
  details?: unknown;
};

type UsageTotals = {
  input: number | null;
  output: number | null;
  total: number | null;
  cached: number | null;
};

function latestPublished(versions: AgentVersion[]): AgentVersion | null {
  return versions.reduce<AgentVersion | null>(
    (best, version) => (best === null || version.version_number > best.version_number ? version : best),
    null,
  );
}

export default function AgentPlaygroundClient({ agentId }: { agentId: string }) {
  const { t, locale, formatDurationMs } = useI18n();
  const { connected, workspaceId, accessToken, sessionId, permissions } = useFrontendSession();
  const { approvalBlock, rememberVotes } = useApprovalVotes();

  const loadVersions = useCallback((auth: AuthInput) => listAgentVersions(auth, agentId), [agentId]);
  const versions = useWorkspaceData<AgentVersion[]>(
    loadVersions,
    `agent-versions:${workspaceId}:${agentId}`,
  );
  const versionList = versions.data ?? [];

  // Query parameters are read after mount so server and client render the
  // same markup; `?run=` is a recovery pointer, not persisted state.
  const [urlParams, setUrlParams] = useState<{ version: string | null; run: string | null } | null>(null);

  const [selectedVersionId, setSelectedVersionId] = useState("");
  const [inputText, setInputText] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const [runStatus, setRunStatus] = useState<string | null>(null);
  const [assistantOutput, setAssistantOutput] = useState("");
  const [finalOutput, setFinalOutput] = useState<string | null>(null);
  const [failureCode, setFailureCode] = useState<string | null>(null);
  const [activity, setActivity] = useState<ActivityEntry[]>([]);
  const [usage, setUsage] = useState<UsageTotals | null>(null);
  const [approval, setApproval] = useState<Approval | null>(null);
  const [streaming, setStreaming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deciding, setDeciding] = useState<"approve" | "deny" | null>(null);
  const [recovered, setRecovered] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Single liveness token for every async writer on this page. It is
  // bumped on session/workspace change, agent change, unmount, version
  // switch and re-run, so no earlier response can write back.
  const generationRef = useRef(0);
  const streamRef = useRef<AbortController | null>(null);
  const recoveryRef = useRef<string | null>(null);
  // The highest sequence this page has processed for the current run. It is
  // the cursor a reconnect resumes from: the backend replays the durable log
  // after it, so a dropped connection costs frames, not the run.
  const lastSequenceRef = useRef(0);

  const abortStream = useCallback(() => {
    streamRef.current?.abort();
    streamRef.current = null;
  }, []);

  const resetRun = useCallback(() => {
    lastSequenceRef.current = 0;
    setRunId(null);
    setRunStatus(null);
    setAssistantOutput("");
    setFinalOutput(null);
    setFailureCode(null);
    setActivity([]);
    setUsage(null);
    setApproval(null);
    setStreaming(false);
    setBusy(false);
    setDeciding(null);
    setRecovered(false);
    setError(null);
    setNotice(null);
  }, []);

  useEffect(() => {
    generationRef.current += 1;
    abortStream();
    recoveryRef.current = null;
    resetRun();
    setSelectedVersionId("");
    setInputText("");
    setUrlParams(
      typeof window === "undefined"
        ? { version: null, run: null }
        : {
            version: new URLSearchParams(window.location.search).get("version"),
            run: new URLSearchParams(window.location.search).get("run"),
          },
    );
    return () => {
      // Unmount only stops reading the stream in this browser. It never
      // cancels the run on the server.
      generationRef.current += 1;
      abortStream();
    };
  }, [sessionId, agentId, abortStream, resetRun]);

  const syncUrl = useCallback((versionId: string, currentRunId: string | null) => {
    if (typeof window === "undefined") return;
    const url = new URL(window.location.href);
    if (versionId) url.searchParams.set("version", versionId);
    else url.searchParams.delete("version");
    if (currentRunId) url.searchParams.set("run", currentRunId);
    else url.searchParams.delete("run");
    window.history.replaceState(null, "", `${url.pathname}${url.search}`);
  }, []);

  // Default version: the URL pointer when it is valid, otherwise the
  // latest published version. Drafts are never runnable here.
  useEffect(() => {
    if (!versions.loaded || urlParams === null || urlParams.run || selectedVersionId) return;
    const fromUrl =
      urlParams.version && versionList.some((version) => version.id === urlParams.version)
        ? urlParams.version
        : null;
    const fallback = latestPublished(versionList);
    setSelectedVersionId(fromUrl ?? fallback?.id ?? "");
  }, [versions.loaded, versionList, urlParams, selectedVersionId]);

  const applyRun = useCallback((run: AgentRun) => {
    setRunId(run.id);
    setRunStatus(run.status);
    if (run.status !== "WAITING_APPROVAL") {
      setApproval((current) => current?.decision_status === "PENDING" ? null : current);
    }
    setFailureCode(run.failure_code);
    setFinalOutput(run.final_output);
    setUsage({
      input: run.total_input_tokens,
      output: run.total_output_tokens,
      total: run.total_tokens,
      cached: run.total_cached_tokens,
    });
  }, []);

  /**
   * Loads the action the run is currently waiting on. The backend orders
   * approvals by (created_at, id), so the newest PENDING entry is the
   * current one — which is what sequential approvals need.
   */
  const loadPendingApproval = useCallback(
    async (currentRunId: string, generation: number) => {
      const list = await pendingRunApprovals(workspaceId, currentRunId, accessToken);
      if (generationRef.current !== generation) return;
      const pending = [...list].reverse().find((item) => item.decision_status === "PENDING") ?? null;
      setApproval(pending);
    },
    [workspaceId, accessToken],
  );

  /** Reads the persisted Run back and lets it overrule the stream. */
  const reconcile = useCallback(
    async (currentRunId: string, generation: number) => {
      const run = await getAgentRun({ workspaceId, accessToken }, currentRunId);
      if (generationRef.current !== generation) return;
      applyRun(run);
      if (run.status === "WAITING_APPROVAL") await loadPendingApproval(currentRunId, generation);
    },
    [workspaceId, accessToken, applyRun, loadPendingApproval],
  );

  const pushActivity = useCallback((entry: ActivityEntry) => {
    // Keyed by (sequence, type), so an event that arrives twice -- a replay
    // that overlaps what the live stream already delivered -- lands on the
    // entry it already produced instead of a duplicate row.
    setActivity((current) =>
      current.some((existing) => existing.key === entry.key) ? current : [...current, entry],
    );
  }, []);

  /**
   * Translates one runtime event into product-visible state. Only events
   * that mean something to the person running the agent are surfaced;
   * model internals are not.
   */
  const handleEvent = useCallback(
    (event: AgentEvent, versionId: string) => {
      const key = `${event.sequence}-${event.type}`;
      const payload = event.payload;
      // Only structural events are durable and can be used as replay cursors.
      if (event.type !== "message.delta" && event.sequence > lastSequenceRef.current) {
        lastSequenceRef.current = event.sequence;
      }
      const durationMeta = () => {
        const ms = payloadNumber(payload, "duration_ms");
        return ms === null ? [] : [t("agents.playground.durationMs", { value: formatDurationMs(ms) })];
      };
      const countMeta = () => {
        const count = payloadNumber(payload, "result_count");
        return count === null ? [] : [t("agents.playground.resultCount", { count })];
      };
      const toolMeta = () => {
        const identity = payloadString(payload, "tool_identity");
        const summary = payloadString(payload, "arguments_summary");
        return [
          ...(identity ? [identity] : []),
          ...(summary ? [`${t("runEvidence.arguments")}: ${summary}`] : []),
        ];
      };

      switch (event.type) {
        case "run.started":
          setRunId(event.run_id);
          setRunStatus("RUNNING");
          syncUrl(versionId, event.run_id);
          break;
        case "message.delta": {
          const delta = payloadString(payload, "delta");
          if (delta !== null) setAssistantOutput((current) => current + delta);
          break;
        }
        case "context.budget":
          pushActivity({
            key,
            label: t("agents.playground.contextAdjusted"),
            meta: [],
            details: payload,
          });
          break;
        case "retrieval.started":
          pushActivity({ key, label: t("agents.playground.retrievalStarted"), meta: [] });
          break;
        case "retrieval.completed":
          pushActivity({
            key,
            label: t("agents.playground.retrievalCompleted"),
            meta: [...countMeta(), ...durationMeta()],
          });
          break;
        case "rerank.completed":
          pushActivity({
            key,
            label: t("agents.playground.rerankCompleted"),
            meta: [...countMeta(), ...durationMeta()],
          });
          break;
        case "tool.requested":
          pushActivity({ key, label: t("agents.playground.toolRequested"), meta: toolMeta() });
          break;
        case "subagent.progress":
        case "tool.progress": {
          const label = progressLabel(event, locale === "zh-CN");
          if (label) pushActivity({ key, label, meta: [] });
          break;
        }
        case "tool.started":
          pushActivity({ key, label: t("agents.playground.toolStarted"), meta: toolMeta() });
          break;
        case "tool.completed": {
          const toolStatus = payloadString(payload, "status") ?? undefined;
          pushActivity({
            key,
            label: t("agents.playground.toolCompleted"),
            status: toolStatus,
            meta: [
              ...toolMeta(),
              ...durationMeta(),
              ...(toolStatus === "UNKNOWN_OUTCOME" ? [t("agents.playground.unknownOutcome")] : []),
            ],
          });
          break;
        }
        case "tool.failed": {
          const code = payloadString(payload, "error_code");
          pushActivity({
            key,
            label: t("agents.playground.toolFailed"),
            status: "FAILED",
            meta: [
              ...toolMeta(),
              ...durationMeta(),
            ],
            details: code ? { error_code: code } : undefined,
          });
          break;
        }
        case "approval.required":
          setRunStatus("WAITING_APPROVAL");
          pushActivity({
            key,
            label: t("agents.playground.approvalRequired"),
            status: "PENDING",
            meta: toolMeta(),
          });
          break;
        case "approval.resolved":
          pushActivity({
            key,
            label: t("agents.playground.approvalResolved"),
            status: payloadString(payload, "decision_status") ?? undefined,
            meta: [],
          });
          break;
        case "usage":
          setUsage({
            input: payloadNumber(payload, "input_tokens"),
            output: payloadNumber(payload, "output_tokens"),
            total: payloadNumber(payload, "total_tokens"),
            cached: payloadNumber(payload, "cached_tokens"),
          });
          break;
        case "run.cancel_requested":
          setRunStatus("CANCEL_REQUESTED");
          break;
        case "run.completed": {
          setRunStatus("SUCCEEDED");
          const output = payloadString(payload, "output");
          if (output !== null) setFinalOutput(output);
          break;
        }
        case "run.failed":
          setRunStatus(payloadString(payload, "status") === "NEEDS_ATTENTION" ? "NEEDS_ATTENTION" : "FAILED");
          setFailureCode(payloadString(payload, "failure_code"));
          break;
        case "run.cancelled":
          setRunStatus("CANCELLED");
          break;
        default:
          break;
      }
    },
    [t, locale, formatDurationMs, pushActivity, syncUrl],
  );

  /**
   * Attaches to a run this page did not start on this connection.
   *
   * Used for both halves of recovery: a `?run=` pointer after a reload,
   * where the cursor is 0 and the whole structure of the run is rebuilt
   * from the durable log, and a live stream that dropped, where the cursor
   * is the last sequence already processed. Either way the events are the
   * same envelopes the first attempt would have received, so they go
   * through the same handler. `message.delta` is deliberately not stored,
   * so a replay rebuilds the run's structure and its final output -- not
   * the typing animation, and never a second copy of the answer.
   */
  const followRun = useCallback(
    async (
      targetRunId: string,
      versionId: string,
      generation: number,
      controller: AbortController,
    ) => {
      await followAgentRun(
        { workspaceId, accessToken },
        {
          runId: targetRunId,
          afterSequence: lastSequenceRef.current,
          signal: controller.signal,
          onEvent: (event) => {
            if (generationRef.current !== generation) return;
            handleEvent(event, versionId);
          },
        },
      );
    },
    [workspaceId, accessToken, handleEvent],
  );

  async function startRun() {
    const text = inputText.trim();
    if (!text || !selectedVersionId || streaming || busy || !permissions?.includes("agent_run")) return;
    abortStream();
    const controller = new AbortController();
    streamRef.current = controller;
    const generation = (generationRef.current += 1);
    const isCurrent = () => generationRef.current === generation;

    const versionId = selectedVersionId;
    resetRun();
    setRunStatus("RUNNING");
    setStreaming(true);
    setRecovered(false);
    syncUrl(versionId, null);

    const observed: { id: string | null } = { id: null };
    // A dropped connection is not a dropped run: the run keeps going on the
    // server, and the durable event log lets this page rejoin at the last
    // sequence it processed. Bounded, because a follow that keeps failing is
    // something to report rather than something to retry forever -- and the
    // persisted run is still readable through `Refresh`.
    let attempt = 0;
    for (;;) {
      try {
        if (attempt === 0) {
          await streamAgentRun(
            { workspaceId, accessToken },
            {
              agentVersionId: versionId,
              inputText: text,
              signal: controller.signal,
              onEvent: (event) => {
                if (!isCurrent()) return;
                observed.id = event.run_id;
                handleEvent(event, versionId);
              },
            },
          );
        } else {
          await followRun(observed.id as string, versionId, generation, controller);
        }
        break;
      } catch (caught) {
        if (!isCurrent() || controller.signal.aborted) return;
        attempt += 1;
        // Nothing to reconnect to, a refusal from the server rather than a
        // broken pipe, or too many tries: this is a real failure.
        const refused = caught instanceof ApiError && caught.status >= 400;
        if (observed.id === null || refused || attempt > MAX_FOLLOW_ATTEMPTS) {
          setStreaming(false);
          if (observed.id === null) {
            // The stream never produced a run, so there is nothing to
            // track: leaving the RUNNING badge up (with its refresh button,
            // which is a no-op without a run id) would promise progress
            // that does not exist.
            setRunStatus(null);
          }
          setError(toApiError(caught, t("errors.requestFailed")));
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, RECONNECT_BACKOFF_MS * attempt));
        if (!isCurrent() || controller.signal.aborted) return;
      }
    }
    if (!isCurrent()) return;
    setStreaming(false);
    // Reaching end-of-stream is not a failure: the backend closes the
    // stream when a run pauses for approval as well as when it ends.
    const settledRunId = observed.id;
    if (settledRunId) {
      try {
        await reconcile(settledRunId, generation);
      } catch (caught) {
        if (isCurrent()) setError(toApiError(caught, t("errors.requestFailed")));
      }
    }
  }

  async function cancelRun() {
    if (!runId || busy || deciding || !permissions?.includes("agent_run")) return;
    const generation = generationRef.current;
    setBusy(true);
    setError(null);
    try {
      // Cancelling is a server decision; the local stream keeps reading
      // so the run's own cancellation events still arrive.
      const run = await cancelAgentRun({ workspaceId, accessToken }, runId);
      if (generationRef.current !== generation) return;
      applyRun(run);
    } catch (caught) {
      if (generationRef.current === generation) setError(toApiError(caught, t("errors.requestFailed")));
    } finally {
      if (generationRef.current === generation) setBusy(false);
    }
  }

  async function refreshStatus() {
    if (!runId) return;
    const generation = generationRef.current;
    setBusy(true);
    setError(null);
    try {
      await reconcile(runId, generation);
    } catch (caught) {
      if (generationRef.current === generation) setError(toApiError(caught, t("errors.requestFailed")));
    } finally {
      if (generationRef.current === generation) setBusy(false);
    }
  }

  async function decide(decision: "approve" | "deny") {
    if (!approval || !permissions?.includes("approve_action") || busy || deciding) return;
    if (decision === "approve" && approvalBlock(approval)) return;
    const generation = generationRef.current;
    setDeciding(decision);
    setError(null);
    try {
      // The backend resumes the run durably and answers over HTTP; there
      // is no resume stream to reconnect to.
      const result = await decideApproval(workspaceId, approval.id, decision, accessToken);
      if (generationRef.current !== generation) return;
      if (decision === "approve") rememberVotes([result.approval]);
      setApproval(result.approval);
      setRunStatus(result.run_status);
      if (result.approval.decision_status !== "PENDING") await reconcile(result.run_id, generation);
    } catch (caught) {
      if (generationRef.current === generation) setError(toApiError(caught, t("errors.requestFailed")));
    } finally {
      if (generationRef.current === generation) setDeciding(null);
    }
  }

  // Refresh recovery: a `?run=` pointer adopts the existing run instead of
  // starting a new one. The persisted record is read first because it is the
  // authority on status, usage and ownership; the durable event log is then
  // replayed from the beginning so the activity timeline comes back too, and
  // -- if the run is still going -- the replay runs straight on into the live
  // stream. A reload therefore resumes the run rather than merely reporting it.
  useEffect(() => {
    if (!connected || urlParams === null || !urlParams.run) return;
    const targetRunId = urlParams.run;
    const recoveryKey = `${sessionId}:${agentId}:${targetRunId}`;
    if (recoveryRef.current === recoveryKey) return;
    recoveryRef.current = recoveryKey;

    const generation = generationRef.current;
    setBusy(true);
    void (async () => {
      try {
        const run = await getAgentRun({ workspaceId, accessToken }, targetRunId);
        if (generationRef.current !== generation) return;
        // Ownership: the run's version must belong to this agent, so a
        // run from another agent can never be adopted by this page.
        const version = await getAgentVersion({ workspaceId, accessToken }, agentId, run.agent_version_id);
        if (generationRef.current !== generation) return;
        if (version.agent_id !== agentId) {
          setError(new ApiError("AGENT_RUN_NOT_FOUND", t("agents.playground.runNotOwned"), 404));
          return;
        }
        applyRun(run);
        setSelectedVersionId(run.agent_version_id);
        // Null when the reader may see the run but not its content; the
        // composer is then empty rather than showing the string "null".
        setInputText(run.input_text ?? "");
        setAssistantOutput(run.final_output ?? "");
        setRecovered(true);
        if (run.status === "WAITING_APPROVAL") await loadPendingApproval(targetRunId, generation);

        // Adoption is done; what follows can take as long as the run does, and
        // holding `busy` across it would disable Cancel on the run being
        // recovered -- exactly the control that reload is meant to give back.
        setBusy(false);

        // Replay from sequence 0. The stream stays open past the replay when
        // the run has not finished, which is what makes a reload mid-run keep
        // streaming instead of freezing on the last persisted snapshot.
        abortStream();
        const controller = new AbortController();
        streamRef.current = controller;
        lastSequenceRef.current = 0;
        setStreaming(true);
        try {
          await followRun(targetRunId, run.agent_version_id, generation, controller);
        } finally {
          if (generationRef.current === generation && !controller.signal.aborted) {
            setStreaming(false);
          }
        }
        if (generationRef.current !== generation || controller.signal.aborted) return;
        // The stream ends at a pause as well as at the end, so the persisted
        // record settles the outcome exactly as it does for a fresh run.
        await reconcile(targetRunId, generation);
      } catch (caught) {
        if (generationRef.current === generation) setError(toApiError(caught, t("errors.requestFailed")));
      } finally {
        if (generationRef.current === generation) setBusy(false);
      }
    })();
  }, [
    connected,
    urlParams,
    sessionId,
    agentId,
    workspaceId,
    accessToken,
    applyRun,
    loadPendingApproval,
    abortStream,
    followRun,
    reconcile,
    t,
  ]);

  function switchVersion(versionId: string) {
    // A different version is a different run surface: stop reading the
    // old stream and clear anything that belonged to it.
    generationRef.current += 1;
    abortStream();
    recoveryRef.current = null;
    resetRun();
    setSelectedVersionId(versionId);
    syncUrl(versionId, null);
  }

  if (!connected) {
    return (
      <div className="page glass-build" data-build-area="agents">
        <header className="page-header">
          <h1>{t("agents.playground.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.agents" />
      </div>
    );
  }

  const selectedVersion = versionList.find((version) => version.id === selectedVersionId) ?? null;
  const displayedOutput = finalOutput ?? assistantOutput;
  const canRun = permissions?.includes("agent_run") && Boolean(selectedVersionId) && inputText.trim().length > 0 && !streaming && !busy;
  const cancellable = permissions?.includes("agent_run") && runId !== null &&
    (runStatus === "RUNNING" || runStatus === "WAITING_APPROVAL" || streaming);
  const hintKey = error ? errorHintKey(error) : null;
  // A malformed stream frame is surfaced, never swallowed.
  const errorHint = hintKey
    ? t(hintKey)
    : error?.code === "STREAM_PROTOCOL_ERROR"
      ? t("agents.playground.streamProtocolError")
      : undefined;
  const usageEntries: Array<[string, unknown]> = usage
    ? ([
        [t("agents.playground.inputTokens"), usage.input],
        [t("agents.playground.outputTokens"), usage.output],
        [t("agents.playground.totalTokens"), usage.total],
        [t("agents.playground.cachedTokens"), usage.cached],
      ].filter(([, value]) => value !== null && value !== undefined) as Array<[string, unknown]>)
    : [];

  return (
    <div className="page glass-build" data-build-area="agents">
      <Breadcrumbs
        items={[
          { label: t("nav.agents"), href: "/agents" },
          { label: t("common.detail"), href: `/agents/${agentId}` },
          { label: t("agents.playground.title") },
        ]}
      />
      <header className="page-header">
        <h1>{t("agents.playground.title")}</h1>
      </header>

      <div className="page-toolbar">
        <Link className="button button-ghost" href={`/agents/${agentId}/chat`}>
          {t("agents.chat.entry")}
        </Link>
        {runId && (
          <Link className="button button-ghost" href={`/runs/${encodeURIComponent(runId)}`}>
            {t("agents.playground.openRunDetail")}
          </Link>
        )}
      </div>

      {error && (
        <ErrorState
          code={error.code}
          message={error.message || t("errors.requestFailed")}
          hint={errorHint}
        />
      )}
      {notice && <p className="inline-notice">{notice}</p>}

      <div className="build-playground-grid">
        <Panel
          ariaLabel={t("agents.playground.title")}
          eyebrow={t("agents.playground.publishedVersion")}
          title={t("agents.playground.inputTitle")}
          actions={
            runStatus ? (
              <>
                <StatusBadge status={runStatus} />
                {runStatus === "NEEDS_ATTENTION" && (
                  <span className="inline-notice" role="status">
                    {t("agents.playground.needsAttentionNotice")}{" "}
                    <Link href="/approvals">{t("agents.playground.openApprovals")}</Link>
                  </span>
                )}
                {recovered && <span className="state-hint">{t("agents.playground.recoveredRun")}</span>}
              </>
            ) : undefined
          }
        >
          {versions.error && (
            <ErrorState
              code={versions.error.code}
              message={versions.error.message || t("errors.loadVersions")}
              hint={errorHintKey(versions.error) ? t(errorHintKey(versions.error)!) : undefined}
              onRetry={versions.reload}
            />
          )}
          {versions.loading && !versions.error && <LoadingState />}
          {versions.loaded && !versions.error && versionList.length === 0 && (
            <EmptyState
              title={t("agents.playground.noPublishedVersion")}
              hint={t("agents.playground.publishFirst")}
            />
          )}

          {versionList.length > 0 && (
            <>
              <div className="form-grid">
                <label>
                  {t("agents.version")}
                  <Select
                    value={selectedVersionId}
                    onChange={switchVersion}
                    disabled={streaming || busy}
                    options={versionList.map((version) => ({ value: version.id, label: `v${version.version_number}` }))}
                  />
                </label>
                <label className="query-field">
                  {t("agents.playground.input")}
                  <textarea
                    value={inputText}
                    onChange={(event) => setInputText(event.target.value)}
                    placeholder={t("agents.playground.inputPlaceholder")}
                    rows={4}
                    disabled={streaming}
                  />
                </label>
              </div>

              {selectedVersion && (
                <div>
                  <p className="state-hint">{t("agents.playground.runningVersion", { version: selectedVersion.version_number })}</p>
                  <TechnicalDetails value={{ resolved_spec_hash: selectedVersion.resolved_spec_hash }} />
                </div>
              )}
              <p className="state-hint">{t("agents.playground.immutableHint")}</p>

              <div className="approval-actions">
                <button
                  type="button"
                  className="button button-primary"
                  onClick={() => void startRun()}
                  disabled={!canRun}
                >
                  {streaming ? t("agents.playground.running") : t("agents.playground.run")}
                </button>
                {cancellable && (
                  <button
                    type="button"
                    className="button button-ghost"
                    onClick={() => void cancelRun()}
                    disabled={busy || deciding !== null}
                  >
                    {t("agents.playground.cancel")}
                  </button>
                )}
                {runStatus === "RUNNING" && !streaming && runId && (
                  <button
                    type="button"
                    className="button button-ghost"
                    onClick={() => void refreshStatus()}
                    disabled={busy}
                  >
                    {t("agents.playground.refreshStatus")}
                  </button>
                )}
              </div>

              {runStatus === "CANCEL_REQUESTED" && (
                <p className="state-hint">{t("agents.playground.cancelRequestedHint")}</p>
              )}
              {runStatus === "RUNNING" && !streaming && (
                <p className="state-hint">{t("agents.playground.stillRunning")}</p>
              )}
              {failureCode && (
                <TechnicalDetails value={{ failure_code: failureCode }} />
              )}
            </>
          )}
        </Panel>
        <div className="build-playground-results">
          {(displayedOutput || streaming) && (
            <Panel ariaLabel={t("agents.playground.assistant")} title={t("agents.playground.assistant")}>
              <p className="playground-output">{displayedOutput}</p>
              {usageEntries.length > 0 && (
                <>
                  <p className="eyebrow">{t("agents.playground.usage")}</p>
                  <KeyValues entries={usageEntries} />
                </>
              )}
            </Panel>
          )}

          {approval && (
            <Panel ariaLabel={t("agents.playground.approvalRequired")} title={t("agents.playground.approvalRequired")}>
              <article className="approval-card">
                <div className="approval-header">
                  <strong>{approval.tool_identity.replaceAll("_", " ")}</strong>
                  <Link href={`/runs/${encodeURIComponent(approval.run_id)}`}>
                    {t("agents.memory.viewRun")}
                  </Link>
                </div>

                <div className="approval-split">
                  <div className="approval-state-block">
                    <span className="approval-state-label">{t("approvals.card.decision")}</span>
                    <StatusBadge status={approval.decision_status} />
                    {approvalBlock(approval) && <span className="state-hint">{approvalBlock(approval)}</span>}
                    {voteProgress(approval, locale === "zh-CN") && (
                      <span role="status">{voteProgress(approval, locale === "zh-CN")}</span>
                    )}
                  </div>
                  <div className="approval-state-block">
                    <span className="approval-state-label">{t("approvals.card.execution")}</span>
                    <StatusBadge status={approval.execution_status} />
                  </div>
                </div>

                {approval.safe_failure_message && approval.safe_failure_message !== approval.failure_code && (
                  <p className="state-hint">{approval.safe_failure_message}</p>
                )}
                <TechnicalDetails value={{
                  tool_identity: approval.tool_identity,
                  run_id: approval.run_id,
                  failure_code: approval.failure_code,
                }} />
                {Object.keys(approval.canonical_arguments ?? {}).length > 0 && (
                  <TechnicalDetails
                    summary={t("approvals.card.technicalArguments")}
                    value={approval.canonical_arguments}
                  />
                )}

                {approval.decision_status === "PENDING" && (
                  <div className="approval-actions">
                    <button
                      type="button"
                      className="button button-ghost"
                      onClick={() => void decide("deny")}
                      disabled={deciding !== null || busy || !permissions?.includes("approve_action")}
                    >
                      {deciding === "deny" ? t("approvals.card.denying") : t("approvals.card.deny")}
                    </button>
                    <button
                      type="button"
                      className="button button-primary"
                      onClick={() => void decide("approve")}
                      disabled={deciding !== null || busy || !!approvalBlock(approval) || !permissions?.includes("approve_action")}
                    >
                      {deciding === "approve" ? t("approvals.card.approving") : t("approvals.card.approve")}
                    </button>
                    {deciding !== null && approval.required_approvals !== 2 && (
                      <p className="state-hint">{t("agents.playground.resuming")}</p>
                    )}
                  </div>
                )}
              </article>
            </Panel>
          )}

          {activity.length > 0 && (
            <Panel ariaLabel={t("agents.playground.activity")} title={t("agents.playground.activity")}>
              <div className="timeline">
                {activity.map((entry) => (
                  <article className="timeline-entry" key={entry.key}>
                    <span className="timeline-dot tone-info" aria-hidden="true" />
                    <div className="timeline-body">
                      <div className="timeline-title">
                        <strong>{entry.label}</strong>
                        {entry.status && <StatusBadge status={entry.status} />}
                        {entry.meta.map((meta) => (
                          <span className="timeline-meta" key={meta}>
                            {meta}
                          </span>
                        ))}
                      </div>
                      {entry.details !== undefined && (
                        <TechnicalDetails summary={t("common.technicalDetails")} value={entry.details} />
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </Panel>
          )}
        </div>
      </div>
    </div>
  );
}
