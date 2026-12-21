"use client";

import { useEffect, useRef, useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import { InlineError } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import { useI18n } from "@/i18n/provider";
import { type ApiError, toApiError } from "@/lib/api/client";
import {
  executeScoringRun, getScoringRunStatus, scoringPhase, type ScoringRunSummary,
} from "@/lib/api/evaluation";

export default function ScoringRunStatus({ run, onChange }: {
  run: ScoringRunSummary;
  onChange: (row: ScoringRunSummary) => void;
}) {
  const { workspaceId, accessToken, permissions, connected, sessionId } = useFrontendSession();
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);
  const execution = useRef(0);
  const [retry, setRetry] = useState(0);
  const phase = scoringPhase(run);
  const pending = phase === "PENDING";
  const running = phase === "QUEUED" || phase === "RUNNING";
  const needsDetails = phase === "FAILED" && !run.metrics_snapshot;

  // A submission may already have been dispatched. Ignore obsolete replies
  // without cancelling the job or repeating the POST.
  useEffect(() => {
    setBusy(false);
    setError(null);
    setRetry(0);
    return () => { execution.current++; };
  }, [sessionId, workspaceId, run.id]);

  useEffect(() => {
    if (!connected || busy || (!running && !needsDetails && !retry)) return;
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const next = await getScoringRunStatus({ workspaceId, accessToken }, run.id, controller.signal);
        if (controller.signal.aborted) return;
        setError(null);
        setRetry(0);
        onChange(next);
        if (["QUEUED", "RUNNING"].includes(scoringPhase(next))) {
          timer = window.setTimeout(poll, 2500);
        }
      } catch (caught) {
        if (!controller.signal.aborted) setError(toApiError(caught, ""));
      }
    }
    timer = window.setTimeout(poll, retry || needsDetails ? 0 : 2500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [connected, sessionId, workspaceId, accessToken, run.id, running, needsDetails, busy, retry, onChange]);

  async function execute() {
    if (busy || !pending || !connected || !permissions?.includes("evaluation_manage")) return;
    const request = ++execution.current;
    setBusy(true);
    try {
      const next = await executeScoringRun({ workspaceId, accessToken }, run.id);
      if (request !== execution.current) return;
      onChange(next);
      setError(null);
    } catch (caught) {
      if (request === execution.current) setError(toApiError(caught, ""));
    } finally {
      if (request === execution.current) setBusy(false);
    }
  }

  const code = run.metrics_snapshot?.error_code;
  return (
    <div aria-live="polite">
      <StatusBadge status={phase} />
      {phase === "FAILED" && typeof code === "string" && <span> · {code}</span>}
      {pending && !error && connected && permissions?.includes("evaluation_manage") && (
        <button type="button" className="button button-ghost button-sm" disabled={busy} onClick={execute}>
          {zh ? "执行重评分" : "Execute re-score"}
        </button>
      )}
      {error && <>
        <InlineError error={error} fallback={t("errors.requestFailed")} />
        <button type="button" className="button button-ghost button-sm" onClick={() => setRetry(n => n + 1)}>
          {zh ? "重新查询状态" : "Check status again"}
        </button>
      </>}
    </div>
  );
}
