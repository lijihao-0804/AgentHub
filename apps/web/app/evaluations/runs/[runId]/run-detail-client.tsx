"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import TechnicalDetails from "@/components/ui/technical-details";
import StatusBadge from "@/components/ui/status-badge";
import Breadcrumbs from "@/components/layout/breadcrumbs";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  CANCELLABLE_RUN_STATUSES,
  EvaluationExperimentDetail,
  EvaluationExperimentRun,
  EvaluationExperimentRunProgress,
  EvidenceAssessmentSummary,
  ScoringRunSummary,
  TERMINAL_RUN_STATUSES,
  cancelExperimentRun,
  createScoringRun,
  getExperiment,
  getExperimentRun,
  getExperimentRunProgress,
  listEvidenceAssessments,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import RunWorkflow from "@/app/evaluations/runs/[runId]/workflow-sections";
import RunEvidenceTrail from "@/components/evaluation/run-evidence-trail";
import ScoringRunStatus from "@/components/evaluation/scoring-run-status";
import RunStatistics from "@/components/evaluation/run-statistics";
import CrossDomainReport from "@/components/evaluation/cross-domain-report";
import { ClosedMovement } from "@/components/evaluation/closed-movement";
import RunCaseEvidence from "@/components/evaluation/run-case-evidence";
import BlindReview from "./blind-review";
import ExternalRunResults from "./external-results";

const POLL_INTERVAL_MS = 2500;

export default function RunDetailClient({ runId, blindOnly = false }: { runId: string; blindOnly?: boolean }) {
  const { sessionId, workspaceId, connected, permissions } = useFrontendSession();
  const { locale } = useI18n();
  const key = [sessionId, workspaceId, runId].join(":");
  // The dedicated reviewer link never mounts the score or case detail loaders.
  if (blindOnly) {
    if (!connected) return <SessionRequired contextKey="session.context.evaluations" />;
    if (!permissions?.includes("evaluation_manage")) {
      return <p role="alert">{locale === "zh-CN" ? "没有评测管理权限。" : "Evaluation management permission required."}</p>;
    }
    return <div className="page operations-page evaluation-data-page" key={key}>
      <BlindReview runId={runId} onClose={() => window.location.assign("/evaluations")} />
    </div>;
  }
  return <RunDetailSession key={key} runId={runId} />;
}

function RunDetailSession({ runId }: { runId: string }) {
  const { t, purposeLabel, formatDateTime, formatNumber, locale, errorText } = useI18n();
  const { workspaceId, accessToken, connected, sessionId, permissions } = useFrontendSession();
  const canRun = permissions?.includes("evaluation_run") === true;
  const canManage = permissions?.includes("evaluation_manage") === true;
  const [reviewOpen, setReviewOpen] = useState(false);
  const inputRef = useRef({ workspaceId, accessToken });
  inputRef.current = { workspaceId, accessToken };
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  const [run, setRun] = useState<EvaluationExperimentRun | null>(null);
  const [progress, setProgress] = useState<EvaluationExperimentRunProgress | null>(null);
  const [experiment, setExperiment] = useState<EvaluationExperimentDetail | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [experimentError, setExperimentError] = useState<ApiError | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState<ApiError | null>(null);
  const [assessment, setAssessment] = useState<EvidenceAssessmentSummary | null>(null);
  const [rescoring, setRescoring] = useState(false);
  const [rescoreResult, setRescoreResult] = useState<ScoringRunSummary | null>(null);
  const [rescoreError, setRescoreError] = useState<ApiError | null>(null);

  useEffect(() => {
    setRun(null);
    setProgress(null);
    setExperiment(null);
    setError(null);
    setExperimentError(null);
    setLoading(false);
    setLoaded(false);
    setCancelling(false);
    setCancelError(null);
    setAssessment(null);
    setRescoring(false);
    setRescoreResult(null);
    setRescoreError(null);
  }, [sessionId]);

  const load = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    try {
      const nextRun = await getExperimentRun({ workspaceId, accessToken }, runId);
      if (activeSessionRef.current !== requestSessionId) return;
      setRun(nextRun);
      if (!nextRun.external_execution && CANCELLABLE_RUN_STATUSES.has(nextRun.status)) {
        const nextProgress = await getExperimentRunProgress({ workspaceId, accessToken }, runId);
        if (activeSessionRef.current !== requestSessionId) return;
        setProgress(nextProgress);
      } else {
        setProgress(null);
      }
      setLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, runId, sessionId]);

  // Initial load + experiment metadata (variant labels for the workflow).
  useEffect(() => {
    if (connected && !loaded) void load();
  }, [connected, loaded, load]);

  useEffect(() => {
    if (!connected || !run || run.external_execution) return;
    const requestSessionId = sessionId;
    setExperimentError(null);
    getExperiment({ workspaceId, accessToken }, run.experiment_id)
      .then((nextExperiment) => {
        if (activeSessionRef.current === requestSessionId) setExperiment(nextExperiment);
      })
      .catch((caught) => {
        if (activeSessionRef.current === requestSessionId) setExperimentError(toApiError(caught, ""));
      });
  }, [connected, run, workspaceId, accessToken, sessionId]);

  const active = run !== null && !TERMINAL_RUN_STATUSES.has(run.status);

  useEffect(() => {
    if (!connected || !run || run.external_execution || !TERMINAL_RUN_STATUSES.has(run.status)) return;
    const requestSessionId = sessionId;
    listEvidenceAssessments({ workspaceId, accessToken }, run.id)
      .then((rows) => {
        if (activeSessionRef.current === requestSessionId) setAssessment(rows[0] ?? null);
      })
      .catch(() => {
        // Older runs without evidence assessments simply omit the card.
      });
  }, [connected, run, workspaceId, accessToken, sessionId]);

  async function requestRescore() {
    if (!canManage || !run || run.external_execution || rescoring || rescoreResult?.state === "PENDING") return;
    setRescoreError(null);
    const requestSessionId = sessionId;
    setRescoring(true);
    try {
      const created = await createScoringRun({ workspaceId, accessToken }, run.id, { execute: true });
      if (activeSessionRef.current === requestSessionId) setRescoreResult(created);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setRescoreError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setRescoring(false);
    }
  }

  // Poll run + progress while the run is active and the page is visible.
  useEffect(() => {
    if (!connected || !active) return;
    let stopped = false;
    const requestSessionId = sessionId;
    const poll = async () => {
      if (document.hidden || stopped) return;
      try {
        const nextRun = await getExperimentRun(inputRef.current, runId);
        if (stopped || activeSessionRef.current !== requestSessionId) return;
        setRun(nextRun);
        if (!nextRun.external_execution && CANCELLABLE_RUN_STATUSES.has(nextRun.status)) {
          const nextProgress = await getExperimentRunProgress(inputRef.current, runId);
          if (stopped || activeSessionRef.current !== requestSessionId) return;
          setProgress(nextProgress);
        } else {
          setProgress(null);
        }
      } catch {
        // Transient polling errors are tolerated; the next tick retries.
      }
    };
    const interval = window.setInterval(() => void poll(), POLL_INTERVAL_MS);
    const onVisible = () => {
      if (!document.hidden) void poll();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stopped = true;
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [connected, active, runId, sessionId]);

  async function requestCancel() {
    if (!canRun) return;
    setCancelError(null);
    const requestSessionId = sessionId;
    setCancelling(true);
    try {
      const nextRun = await cancelExperimentRun({ workspaceId, accessToken }, runId);
      if (activeSessionRef.current !== requestSessionId) return;
      // A cancellation acknowledgement can omit the read-only execution projection.
      setRun(run?.external_execution ? { ...nextRun, external_execution: run.external_execution } : nextRun);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setCancelError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setCancelling(false);
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page evaluation-data-page">
        <header className="page-header">
          <h1>
            {t("evaluation.run.title")}
          </h1>
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  const terminal = run !== null && TERMINAL_RUN_STATUSES.has(run.status);
  const cancelRequested = run?.status === "CANCEL_REQUESTED";
  const reviewAvailable = canManage && run?.split === "DEV" && !run.external_execution;
  const failureMessage = !run?.external_execution ? run?.safe_failure_message :
    run.failure_code === "EXTERNAL_OVER_BUDGET"
      ? locale === "zh-CN"
        ? "已知成本超过预算，运行已封账。未上报的试次仍计入全计划分母。"
        : "Known costs exceeded the budget. The run is closed. Unreported trials still count toward the planned total."
      : null;
  if (reviewAvailable && reviewOpen) {
    return (
      <div className="page operations-page evaluation-data-page">
        <BlindReview runId={run.id} onClose={() => setReviewOpen(false)} />
      </div>
    );
  }

  return (
    <div className="page operations-page evaluation-data-page">
      <Breadcrumbs
        items={[
          { label: t("nav.evaluations"), href: "/evaluations" },
          // The owning experiment is only linkable once the run has loaded.
          {
            label: t("evaluation.overview.experiments"),
            href: run
              ? `/evaluations/experiments/${encodeURIComponent(run.experiment_id)}`
              : "/evaluations/experiments",
          },
          { label: t("evaluation.run.title") },
        ]}
      />
      <header className="page-header">
        <h1>
          {t("evaluation.run.title")}{" "}
          {run && <StatusBadge status={run.status} />}
        </h1>
        {reviewAvailable && (
          <button type="button" className="button button-ghost" onClick={() => setReviewOpen(true)}>
            {locale === "zh-CN" ? "进入盲审" : "Open blind review"}
          </button>
        )}
      </header>

      {error && (
        <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void load()} />
      )}
      {loading && !run && !error && <LoadingState />}
      {loaded && !run && !error && (
        <EmptyState title={t("evaluation.run.notFound")} hint={t("evaluation.run.notFoundHint")} />
      )}

      {run && (
        <>
          <div className="evaluation-summary-frame">
            <Panel ariaLabel={t("evaluation.run.eyebrow")}>
              <dl className="evaluation-facts">
                <div>
                  <dt>{t("evaluation.run.facts.status")}</dt>
                  <dd><StatusBadge status={run.status} /></dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.purpose")}</dt>
                  <dd>{purposeLabel(run.purpose)}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.split")}</dt>
                  <dd>{run.split}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.repetitions")}</dt>
                  <dd>{run.repetitions}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.holdoutExposure")}</dt>
                  <dd>{run.holdout_exposure_index ?? "—"}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.started")}</dt>
                  <dd>{run.started_at ? formatDateTime(run.started_at) : "—"}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.run.facts.completed")}</dt>
                  <dd>{run.completed_at ? formatDateTime(run.completed_at) : "—"}</dd>
                </div>
              </dl>
              {(failureMessage || run.failure_code) && (
                <p className="state-hint">
                  {failureMessage || errorText(run.failure_code ?? "", t("errors.requestFailed"))}
                </p>
              )}
              <TechnicalDetails value={{
                run_id: run.id,
                git_commit: run.git_commit,
                dataset_hash: run.dataset_hash,
                experiment_spec_hash: run.experiment_spec_hash,
                ...(run.failure_code ? { failure_code: run.failure_code } : {}),
              }} />
              {run.failure_code === "INTERACTIVE_COST_RESERVATION_UNAVAILABLE" && (
                <p className="inline-notice" role="status">
                  {locale === "zh-CN" ? "本次请求未能预留预算。请核对计费合同、模型配置和案例剩余额度。" : "This run could not reserve its budget. Check the billing contract, model configuration and available case balance."}
                </p>
              )}
              {canRun && CANCELLABLE_RUN_STATUSES.has(run.status) && (
                <div className="form-actions">
                  <button type="button" className="button button-ghost" onClick={() => void requestCancel()} disabled={cancelling}>
                    {cancelling ? t("evaluation.run.cancelling") : t("evaluation.run.cancel")}
                  </button>
                </div>
              )}
              {cancelRequested && <p className="inline-notice">{t("evaluation.run.cancelRequestedNotice")}</p>}
              <InlineError error={cancelError} fallback={t("errors.requestFailed")} />
            </Panel>
          </div>

          {terminal && !run.external_execution && run.closed_report && (
            <>
              <CrossDomainReport report={run.closed_report} />
              <ClosedMovement movement={run.closed_report.movement} />
            </>
          )}

          {run.external_execution && (
            <ExternalRunResults
              key={run.external_execution.plan_hash}
              runId={run.id}
              execution={run.external_execution}
              status={run.status}
            />
          )}

          {!run.external_execution && progress && (
            <Panel title={t("evaluation.run.progress.title")}>
              <div
                className="progress-track"
                role="progressbar"
                aria-valuenow={Math.round(progress.progress * 100)}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-label={t("evaluation.run.progress.percent", { percent: Math.round(progress.progress * 100) })}
              >
                <div className="progress-fill" style={{ width: `${Math.max(progress.progress * 100, 1)}%` }} />
              </div>
              <p className="state-hint">
                {t("evaluation.run.progress.percent", { percent: Math.round(progress.progress * 100) })} ·{" "}
                {t("evaluation.run.progress.total")} {formatNumber(progress.total)} ·{" "}
                {t("evaluation.run.progress.pending")} {formatNumber(progress.pending)} ·{" "}
                {t("evaluation.run.progress.running")} {formatNumber(progress.running)} ·{" "}
                {t("evaluation.run.progress.completed")} {formatNumber(progress.completed)} ·{" "}
                {t("evaluation.run.progress.failed")} {formatNumber(progress.failed)} ·{" "}
                {t("evaluation.run.progress.cancelled")} {formatNumber(progress.cancelled)}
              </p>
            </Panel>
          )}

          {!run.external_execution && experimentError && (
            <ErrorState
              code={experimentError.code}
              message={experimentError.message || t("errors.loadEvaluation")}
              onRetry={() => {
                if (activeSessionRef.current !== sessionId || !run) return;
                setExperimentError(null);
                getExperiment({ workspaceId, accessToken }, run.experiment_id)
                  .then((nextExperiment) => {
                    if (activeSessionRef.current === sessionId) setExperiment(nextExperiment);
                  })
                  .catch((caught) => {
                    if (activeSessionRef.current === sessionId) setExperimentError(toApiError(caught, ""));
                  });
              }}
            />
          )}
          {!run.external_execution && terminal && assessment && (
            <Panel
              title={locale === "zh-CN" ? "证据核验" : "Evidence"}
              actions={
                canManage ? (
                  <button
                    type="button"
                    className="button button-ghost button-sm"
                    onClick={() => void requestRescore()}
                    disabled={rescoring || rescoreResult?.state === "PENDING"}
                  >
                    {rescoring || rescoreResult?.state === "PENDING"
                      ? locale === "zh-CN"
                        ? "重评分中…"
                        : "Re-scoring…"
                      : locale === "zh-CN"
                        ? "重评分"
                        : "Re-score"}
                  </button>
                ) : undefined
              }
            >
              <div className="run-facts">
                <span>
                  {locale === "zh-CN" ? "核验等级" : "Verified level"}
                  <strong><StatusBadge status={assessment.verified_level} /></strong>
                </span>
                <span>
                  {locale === "zh-CN" ? "完整性" : "Integrity"}
                  <strong><StatusBadge status={String(assessment.dimensions?.evidence_integrity ?? "UNKNOWN")} /></strong>
                </span>
                <span>
                  {locale === "zh-CN" ? "已核验样本" : "Verified trials"}
                  <strong>
                    {`${String(assessment.coverage?.verified_trials ?? assessment.coverage?.verified ?? "—")} / ${String(assessment.coverage?.planned_trials ?? assessment.coverage?.planned ?? "—")}`}
                  </strong>
                </span>
                {rescoreResult && (
                  <div>
                    {locale === "zh-CN" ? "最新重评分" : "Latest re-score"}
                    <strong>v{rescoreResult.revision}</strong>
                    <ScoringRunStatus key={rescoreResult.id} run={rescoreResult} onChange={setRescoreResult} />
                  </div>
                )}
              </div>
              <InlineError error={rescoreError} fallback={t("errors.requestFailed")} />
            </Panel>
          )}
          {!run.external_execution && (
            <>
              <RunEvidenceTrail runId={run.id} assessment={assessment} terminal={terminal} />
              <RunStatistics runId={run.id} refreshKey={run.status} />
              <RunCaseEvidence
                key={`${sessionId}:${run.id}:cases`}
                runId={run.id}
                variants={experiment?.variants ?? []}
                refreshKey={run.status}
              />
              <RunWorkflow
                key={`${sessionId}:${run.id}`}
                input={{ workspaceId, accessToken, sessionId }}
                run={run}
                variants={experiment?.variants ?? []}
                terminal={terminal}
              />
            </>
          )}
        </>
      )}
    </div>
  );
}
