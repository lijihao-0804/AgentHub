"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import PairedSuccess from "@/components/evaluation/paired-success";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  EvaluationCaseResult,
  EvaluationComparison,
  EvaluationExperimentRun,
  EvaluationExperimentVariant,
  EvaluationAblation,
  MetricSnapshotPayload,
  MetricValueView,
  PairedMetricView,
  ReleaseGateDecision,
  ReleaseGatePolicy,
  comparableMetricEntries,
  createExperimentAblation,
  createExperimentComparison,
  createReleaseGateDecision,
  getExperimentAblation,
  getExperimentRunMetrics,
  listExperimentComparisons,
  listExperimentRunCaseResults,
  listReleaseGateDecisions,
  listReleaseGatePolicies,
  materializeExperimentRunMetrics,
  narrowMetricGroup,
  uniqueById,
  upsertById,
} from "@/lib/api/evaluation";
import { executionCoverage, executionMetricInfo, metricDisplayValue } from "@/lib/evaluation-results";
import Link from "next/link";

import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import { useFrontendSession } from "@/components/providers/session-provider";

type AuthInput = { workspaceId: string; accessToken: string; sessionId: number };

type MetricsState =
  | { kind: "loading" }
  | { kind: "notMaterialized" }
  | { kind: "ready"; payload: MetricSnapshotPayload }
  | { kind: "error"; error: ApiError };

function MetricName({ name }: { name: string }) {
  const { locale } = useI18n();
  const info = executionMetricInfo(name, locale);
  if (!info) return <code>{name}</code>;
  return (
    <details className="technical-details">
      <summary>{info.title} · <code>{name}</code></summary>
      <div className="state-hint">{info.hint} {info.scope}</div>
    </details>
  );
}

function executionScore(metric: MetricValueView) {
  const coverage = executionCoverage(metric.details);
  // Preserve older scores without a coverage field, but reject contradictory counts.
  if (coverage?.available === 0 || (!coverage && Object.hasOwn(metric.details ?? {}, "execution_coverage"))) {
    return "—";
  }
  return metricDisplayValue(metric);
}

function MetricStatus({ metric, succeeded }: { metric: MetricValueView; succeeded: boolean }) {
  const { locale } = useI18n();
  if (!executionMetricInfo(metric.name, locale)) {
    return <StatusBadge status={metric.status} tone={succeeded ? undefined : "neutral"} />;
  }
  if (metric.status !== "AVAILABLE") return <StatusBadge status={metric.status} tone="neutral" />;
  if (executionScore(metric) === "—") return <StatusBadge status="UNKNOWN" tone="neutral" />;
  const coverage = executionCoverage(metric.details);
  return <StatusBadge status={metric.status} tone={!coverage || coverage.missing ? "warning" : "info"} />;
}

function CoverageCell({ metric }: { metric: MetricValueView }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const coverage = executionCoverage(metric.details);
  if (!coverage) return <span className="state-hint">{zh ? "覆盖未知" : "Coverage unknown"}</span>;
  return <div className="state-hint">
    {coverage.missing > 0 && <strong>{zh ? "证据不全。" : "Incomplete evidence. "}</strong>}
    {zh
      ? `可评 ${coverage.available}/${coverage.planned} 次，缺证 ${coverage.missing} 次，不适用 ${coverage.not_applicable} 次`
      : `Assessable ${coverage.available}/${coverage.planned} attempts, missing evidence ${coverage.missing}, not applicable ${coverage.not_applicable}`}
  </div>;
}

function MetricReading({ metric, paired = false }: { metric: MetricValueView; paired?: boolean }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  if (!executionMetricInfo(metric.name, locale)) {
    const value = metricDisplayValue(metric);
    return <>{value}{!paired && value !== "—" && metric.numerator != null && metric.denominator != null &&
      <span className="muted"> ({metric.numerator}/{metric.denominator})</span>}</>;
  }
  const score = executionScore(metric);
  return <>
    {score}
    {score !== "—" && !paired && <div className="state-hint">{zh ? "按题等权宏平均" : "Item macro-average"}</div>}
    {paired && <CoverageCell metric={metric} />}
  </>;
}

function comparisonTone(comparison: EvaluationComparison, succeeded: boolean, locale: "zh-CN" | "en-US") {
  if (!succeeded) return "neutral";
  // A completed comparison says nothing about the completeness of execution evidence.
  if (comparison.status === "COMPLETE" &&
      Object.keys(comparison.metrics ?? {}).some(name => executionMetricInfo(name, locale))) return "info";
  return undefined;
}

function isDeprecated(metric: MetricValueView): boolean {
  return (metric.details as { deprecated?: unknown } | null)?.deprecated === true;
}

function StepHeader({ step, title }: { step: number; title: string }) {
  const { t } = useI18n();
  return (
    <div className="workflow-step-header">
      <span className="workflow-step-number" aria-hidden="true">{step}</span>
      <h3><span className="sr-only">{t("evaluation.run.workflow.step", { number: step })} </span>{title}</h3>
    </div>
  );
}

/** Sequential evaluation workflow: Metrics → Comparison → Ablation → Release gate. */
export default function RunWorkflow({
  input,
  run,
  variants,
  terminal,
}: {
  input: AuthInput;
  run: EvaluationExperimentRun;
  variants: EvaluationExperimentVariant[];
  terminal: boolean;
}) {
  const { t, formatDateTime, locale } = useI18n();
  const { permissions } = useFrontendSession();
  const canRun = permissions?.includes("evaluation_run") === true;
  const canManageRelease = permissions?.includes("manage_release") === true;
  const [metrics, setMetrics] = useState<MetricsState>({ kind: "loading" });
  const [materializing, setMaterializing] = useState(false);
  const [metricsError, setMetricsError] = useState<ApiError | null>(null);

  const [comparisons, setComparisons] = useState<EvaluationComparison[] | null>(null);
  const [comparisonsError, setComparisonsError] = useState<ApiError | null>(null);
  const [selectedComparisonId, setSelectedComparisonId] = useState<string | null>(null);
  const [baselineId, setBaselineId] = useState("");
  const [candidateId, setCandidateId] = useState("");
  const [creatingComparison, setCreatingComparison] = useState(false);
  const [comparisonError, setComparisonError] = useState<ApiError | null>(null);

  const [ablation, setAblation] = useState<EvaluationAblation | null>(null);
  const [ablationState, setAblationState] = useState<"loading" | "absent" | "ready" | "error">("loading");
  const [ablationError, setAblationError] = useState<ApiError | null>(null);
  const [creatingAblation, setCreatingAblation] = useState(false);

  const [policies, setPolicies] = useState<ReleaseGatePolicy[] | null>(null);
  const [policiesError, setPoliciesError] = useState<ApiError | null>(null);
  const [policyId, setPolicyId] = useState("");
  const [decisions, setDecisions] = useState<ReleaseGateDecision[]>([]);
  const [decisionsLoaded, setDecisionsLoaded] = useState(false);
  const [decisionsError, setDecisionsError] = useState<ApiError | null>(null);
  const [runningGate, setRunningGate] = useState(false);
  const [gateError, setGateError] = useState<ApiError | null>(null);
  const activeSessionRef = useRef(input.sessionId);
  const activeRunRef = useRef(run.id);
  const activeComparisonRef = useRef(selectedComparisonId);
  const activePolicyRef = useRef(policyId);
  const previousComparisonRef = useRef(selectedComparisonId);
  const ablationRequestGenerationRef = useRef(0);
  const decisionsRequestGenerationRef = useRef(0);
  const ablationMutationGenerationRef = useRef(0);
  const gateMutationGenerationRef = useRef(0);
  activeSessionRef.current = input.sessionId;
  activeRunRef.current = run.id;
  activeComparisonRef.current = selectedComparisonId;
  activePolicyRef.current = policyId;
  // Invalidate both mutation streams synchronously so A→B→A cannot reuse A's generation.
  if (previousComparisonRef.current !== selectedComparisonId) {
    previousComparisonRef.current = selectedComparisonId;
    ablationMutationGenerationRef.current += 1;
    gateMutationGenerationRef.current += 1;
  }

  useEffect(() => {
    setMetrics({ kind: "loading" });
    setMetricsError(null);
    setMaterializing(false);
    setComparisons(null);
    setComparisonsError(null);
    setSelectedComparisonId(null);
    setBaselineId("");
    setCandidateId("");
    setCreatingComparison(false);
    setComparisonError(null);
    setAblation(null);
    setAblationState("loading");
    setAblationError(null);
    setCreatingAblation(false);
    setPolicies(null);
    setPoliciesError(null);
    setPolicyId("");
    setDecisions([]);
    setDecisionsLoaded(false);
    setDecisionsError(null);
    setRunningGate(false);
    setGateError(null);
  }, [input.sessionId, run.id]);

  const succeeded = terminal && run.status === "SUCCEEDED";
  const gateRun = run.purpose === "RELEASE_GATE" && run.split === "HOLDOUT";
  const gateEligible = gateRun && succeeded;

  const loadMetrics = useCallback(async () => {
    const requestSessionId = input.sessionId;
    setMetrics({ kind: "loading" });
    setMetricsError(null);
    try {
      const payload = await getExperimentRunMetrics(input, run.id);
      if (activeSessionRef.current !== requestSessionId) return;
      setMetrics({ kind: "ready", payload });
    } catch (caught) {
      if (activeSessionRef.current !== requestSessionId) return;
      const apiError = toApiError(caught, "");
      if (apiError.code === "EVALUATION_METRICS_NOT_MATERIALIZED") {
        setMetrics({ kind: "notMaterialized" });
      } else {
        setMetrics({ kind: "error", error: apiError });
      }
    }
  }, [run.id, input.sessionId, input.workspaceId, input.accessToken]);

  useEffect(() => {
    if (terminal) void loadMetrics();
  }, [terminal, loadMetrics]);

  async function materialize() {
    if (!canRun) return;
    const requestSessionId = input.sessionId;
    setMaterializing(true);
    setMetricsError(null);
    try {
      const payload = await materializeExperimentRunMetrics(input, run.id);
      if (activeSessionRef.current !== requestSessionId) return;
      setMetrics({ kind: "ready", payload });
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setMetricsError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setMaterializing(false);
    }
  }

  const metricsReady = metrics.kind === "ready";

  const loadComparisons = useCallback(async () => {
    const requestSessionId = input.sessionId;
    setComparisonsError(null);
    try {
      const list = await listExperimentComparisons(input, run.id);
      if (activeSessionRef.current !== requestSessionId) return;
      const uniqueComparisons = uniqueById(list);
      setComparisons(uniqueComparisons);
      setSelectedComparisonId((current) =>
        current && uniqueComparisons.some((comparison) => comparison.id === current)
          ? current
          : uniqueComparisons[uniqueComparisons.length - 1]?.id ?? null,
      );
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setComparisonsError(toApiError(caught, ""));
    }
  }, [run.id, input.sessionId, input.workspaceId, input.accessToken]);

  useEffect(() => {
    if (metricsReady) void loadComparisons();
  }, [metricsReady, loadComparisons]);

  async function createComparison(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canRun) return;
    setComparisonError(null);
    if (!baselineId || !candidateId || baselineId === candidateId) return;
    const requestSessionId = input.sessionId;
    setCreatingComparison(true);
    try {
      const comparison = await createExperimentComparison(input, run.id, {
        baseline_variant_id: baselineId,
        candidate_variant_id: candidateId,
      });
      if (activeSessionRef.current !== requestSessionId) return;
      setComparisons((current) => upsertById(current, comparison));
      setSelectedComparisonId(comparison.id);
      setBaselineId("");
      setCandidateId("");
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setComparisonError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setCreatingComparison(false);
    }
  }

  const selectedComparison = comparisons?.find((c) => c.id === selectedComparisonId) ?? null;

  const loadAblation = useCallback(async () => {
    if (!selectedComparisonId) return;
    const requestSessionId = input.sessionId;
    const requestRunId = run.id;
    const requestComparisonId = selectedComparisonId;
    const requestGeneration = ablationRequestGenerationRef.current + 1;
    ablationRequestGenerationRef.current = requestGeneration;
    const isCurrentRequest = () =>
      activeSessionRef.current === requestSessionId &&
      activeRunRef.current === requestRunId &&
      activeComparisonRef.current === requestComparisonId &&
      ablationRequestGenerationRef.current === requestGeneration;
    setAblationState("loading");
    setAblationError(null);
    try {
      const nextAblation = await getExperimentAblation(input, run.id, selectedComparisonId);
      if (!isCurrentRequest()) return;
      setAblation(nextAblation);
      setAblationState("ready");
    } catch (caught) {
      if (!isCurrentRequest()) return;
      const apiError = toApiError(caught, "");
      if (apiError.code === "ABLATION_NOT_FOUND" || apiError.status === 404) {
        setAblationState("absent");
      } else {
        setAblationError(apiError);
        setAblationState("error");
      }
    }
  }, [selectedComparisonId, run.id, input.sessionId, input.workspaceId, input.accessToken]);

  useEffect(() => {
    setAblation(null);
    setAblationState("loading");
    setAblationError(null);
    setCreatingAblation(false);
    if (selectedComparisonId) void loadAblation();
  }, [selectedComparisonId, loadAblation]);

  async function createAblation() {
    if (!canRun) return;
    if (!selectedComparisonId) return;
    const requestSessionId = input.sessionId;
    const requestRunId = run.id;
    const requestComparisonId = selectedComparisonId;
    const requestGeneration = ablationMutationGenerationRef.current + 1;
    ablationMutationGenerationRef.current = requestGeneration;
    const isCurrentMutation = () =>
      activeSessionRef.current === requestSessionId &&
      activeRunRef.current === requestRunId &&
      activeComparisonRef.current === requestComparisonId &&
      ablationMutationGenerationRef.current === requestGeneration;
    setCreatingAblation(true);
    setAblationError(null);
    try {
      const nextAblation = await createExperimentAblation(input, run.id, selectedComparisonId);
      if (!isCurrentMutation()) return;
      setAblation(nextAblation);
      setAblationState("ready");
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (isCurrentMutation()) {
        setAblationError(apiError);
      }
    } finally {
      if (isCurrentMutation()) {
        setCreatingAblation(false);
      }
    }
  }

  const loadPolicies = useCallback(async () => {
    const requestSessionId = input.sessionId;
    setPoliciesError(null);
    try {
      const nextPolicies = await listReleaseGatePolicies(input);
      if (activeSessionRef.current !== requestSessionId) return;
      setPolicies(uniqueById(nextPolicies));
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setPoliciesError(toApiError(caught, ""));
    }
  }, [input.sessionId, input.workspaceId, input.accessToken]);

  const loadDecisions = useCallback(async () => {
    if (!selectedComparisonId) return;
    const requestSessionId = input.sessionId;
    const requestRunId = run.id;
    const requestComparisonId = selectedComparisonId;
    const requestGeneration = decisionsRequestGenerationRef.current + 1;
    decisionsRequestGenerationRef.current = requestGeneration;
    const isCurrentRequest = () =>
      activeSessionRef.current === requestSessionId &&
      activeRunRef.current === requestRunId &&
      activeComparisonRef.current === requestComparisonId &&
      decisionsRequestGenerationRef.current === requestGeneration;
    setDecisionsError(null);
    try {
      const nextDecisions = await listReleaseGateDecisions(input, run.id, selectedComparisonId);
      if (!isCurrentRequest()) return;
      setDecisions(uniqueById(nextDecisions));
      setDecisionsLoaded(true);
    } catch (caught) {
      if (isCurrentRequest()) setDecisionsError(toApiError(caught, ""));
    }
  }, [selectedComparisonId, run.id, input.sessionId, input.workspaceId, input.accessToken]);

  useEffect(() => {
    if (gateEligible) void loadPolicies();
  }, [gateEligible, loadPolicies]);

  useEffect(() => {
    setDecisions([]);
    setDecisionsLoaded(false);
    setDecisionsError(null);
    setPolicyId("");
    setRunningGate(false);
    setGateError(null);
    if (selectedComparisonId && gateEligible) void loadDecisions();
  }, [selectedComparisonId, gateEligible, loadDecisions]);

  async function runGate() {
    if (!gateEligible || !canManageRelease) return;
    if (!selectedComparisonId || !policyId) return;
    const requestSessionId = input.sessionId;
    const requestRunId = run.id;
    const requestComparisonId = selectedComparisonId;
    const requestPolicyId = policyId;
    const requestGeneration = gateMutationGenerationRef.current + 1;
    gateMutationGenerationRef.current = requestGeneration;
    const isCurrentMutation = () =>
      activeSessionRef.current === requestSessionId &&
      activeRunRef.current === requestRunId &&
      activeComparisonRef.current === requestComparisonId &&
      gateMutationGenerationRef.current === requestGeneration;
    setRunningGate(true);
    setGateError(null);
    try {
      const decision = await createReleaseGateDecision(input, run.id, selectedComparisonId, { policy_id: policyId });
      if (!isCurrentMutation()) return;
      setDecisions((current) => upsertById(current, decision));
      if (activePolicyRef.current === requestPolicyId) setPolicyId("");
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (isCurrentMutation()) {
        setGateError(apiError);
      }
    } finally {
      if (isCurrentMutation()) {
        setRunningGate(false);
      }
    }
  }

  const variantLabel = (id: string) => variants.find((v) => v.id === id)?.label ?? id.slice(0, 8) + "…";

  return (
    <>
      {/* ---------- 1 Metrics ---------- */}
      <Panel ariaLabel={t("evaluation.metrics.stepTitle")}>
        <StepHeader step={1} title={t("evaluation.metrics.stepTitle")} />
        {!terminal && <p className="state-hint">{t("evaluation.run.workflow.needsTerminal")}</p>}
        {terminal && metrics.kind === "notMaterialized" && (
          <div className="state-block state-inline">
            <p className="state-title">{t("evaluation.metrics.notMaterialized")}</p>
            <p className="state-hint">{t("evaluation.metrics.materializeHint")}</p>
            {canRun && <button type="button" className="button button-primary" onClick={() => void materialize()} disabled={materializing}>
              {materializing ? t("evaluation.metrics.materializing") : t("evaluation.metrics.materialize")}
            </button>}
            <InlineError error={metricsError} fallback={t("errors.requestFailed")} />
          </div>
        )}
        {terminal && metrics.kind === "error" && (
          <ErrorState code={metrics.error.code} message={metrics.error.message || t("evaluation.metrics.loadError")} onRetry={() => void loadMetrics()} />
        )}
        {terminal && metrics.kind === "ready" && (
          <MetricsView payload={metrics.payload} variantLabel={variantLabel} succeeded={succeeded} />
        )}
      </Panel>

      {/* ---------- 2 Comparison ---------- */}
      <Panel ariaLabel={t("evaluation.comparison.stepTitle")}>
        <StepHeader step={2} title={t("evaluation.comparison.stepTitle")} />
        {!metricsReady && <p className="state-hint">{t("evaluation.comparison.needsMetrics")}</p>}
        {metricsReady && (
          <>
            {comparisonsError && (
              <ErrorState code={comparisonsError.code} message={comparisonsError.message || t("evaluation.comparison.loadError")} onRetry={() => void loadComparisons()} />
            )}
            {canRun && variants.length >= 2 && (
              <form className="eval-form" onSubmit={createComparison} noValidate>
                <div className="eval-form-title">{t("evaluation.comparison.createTitle")}</div>
                <div className="form-grid">
                  <label>
                    {t("evaluation.comparison.baseline")}
                    <Select
                      value={baselineId}
                      onChange={setBaselineId}
                      options={[{ value: "", label: "—" }, ...variants.map((variant) => ({ value: variant.id, label: variant.label }))]}
                    />
                  </label>
                  <label>
                    {t("evaluation.comparison.candidate")}
                    <Select
                      value={candidateId}
                      onChange={setCandidateId}
                      options={[{ value: "", label: "—" }, ...variants.map((variant) => ({ value: variant.id, label: variant.label }))]}
                    />
                  </label>
                </div>
                {baselineId && candidateId && baselineId === candidateId && (
                  <p className="session-error" role="alert">{t("evaluation.comparison.sameVariantError")}</p>
                )}
                <InlineError error={comparisonError} fallback={t("errors.requestFailed")} />
                <div className="form-actions">
                  <button
                    type="submit"
                    className="button button-primary"
                    disabled={creatingComparison || !baselineId || !candidateId || baselineId === candidateId}
                  >
                    {creatingComparison ? t("evaluation.comparison.creating") : t("evaluation.comparison.create")}
                  </button>
                </div>
              </form>
            )}

            {comparisons && comparisons.length > 0 && (
              <div className="comparison-picker">
                {comparisons.map((comparison) => (
                  <button
                    type="button"
                    key={comparison.id}
                    className={`comparison-option${comparison.id === selectedComparisonId ? " selected" : ""}`}
                    aria-pressed={comparison.id === selectedComparisonId}
                    onClick={() => setSelectedComparisonId(comparison.id)}
                  >
                    {variantLabel(comparison.baseline_variant_id)} → {variantLabel(comparison.candidate_variant_id)}
                    <StatusBadge status={comparison.status} tone={comparisonTone(comparison, succeeded, locale)} />
                  </button>
                ))}
              </div>
            )}
            {comparisons && comparisons.length === 0 && <EmptyState title={t("evaluation.comparison.empty")} />}

            {selectedComparison && <ComparisonView comparison={selectedComparison} variantLabel={variantLabel} succeeded={succeeded} />}
            {selectedComparison && (
              <PairedSuccess key={`${input.sessionId}:${run.id}:${selectedComparison.id}`}
                input={input} runId={run.id} comparisonId={selectedComparison.id} />
            )}
          </>
        )}
      </Panel>

      {/* ---------- 3 Ablation ---------- */}
      <Panel ariaLabel={t("evaluation.ablation.stepTitle")}>
        <StepHeader step={3} title={t("evaluation.ablation.stepTitle")} />
        {!selectedComparison && <p className="state-hint">{t("evaluation.ablation.needsComparison")}</p>}
        {selectedComparison && ablationState === "loading" && <LoadingState />}
        {selectedComparison && ablationState === "error" && ablationError && (
          <ErrorState
            code={ablationError.code}
            message={ablationError.message || t("errors.loadEvaluation")}
            onRetry={() => void loadAblation()}
          />
        )}
        {selectedComparison && ablationState === "absent" && (
          <div className="state-block state-inline">
            <p className="state-title">{t("evaluation.ablation.empty")}</p>
            {canRun && <button type="button" className="button button-primary" onClick={() => void createAblation()} disabled={creatingAblation}>
              {creatingAblation ? t("evaluation.ablation.creating") : t("evaluation.ablation.create")}
            </button>}
            <InlineError error={ablationError} fallback={t("errors.requestFailed")} />
          </div>
        )}
        {selectedComparison && ablation && <AblationView ablation={ablation} variantLabel={variantLabel} />}
      </Panel>

      {/* ---------- 4 Release gate ---------- */}
      <Panel ariaLabel={t("evaluation.gate.stepTitle")}>
        <StepHeader step={4} title={t("evaluation.gate.stepTitle")} />
        <p className="state-hint">{t("evaluation.gate.disclaimer")}</p>
        <p className="state-hint">
          {locale === "zh-CN"
            ? "PASS 为通过，FAIL 为未通过；INCONCLUSIVE 表示证据不足，不能当作通过。请核对后端返回的配对数量、覆盖范围、区间和具体原因。"
            : "PASS passes and FAIL fails. INCONCLUSIVE means insufficient evidence and does not pass. Check the backend's pair counts, coverage, intervals and reasons."}
        </p>
        {!gateEligible && <p className="state-hint">{!gateRun ? t("evaluation.gate.eligibilityNotice") :
          locale === "zh-CN" ? "本次运行尚未成功完成，发布门禁不可用。" :
          "Release checks require a successful parent run."}</p>}
        {gateEligible && !selectedComparison && <p className="state-hint">{t("evaluation.gate.needsComparison")}</p>}
        {gateEligible && selectedComparison && (
          <>
            {policiesError && (
              <ErrorState
                code={policiesError.code}
                message={policiesError.message || t("errors.loadEvaluation")}
                onRetry={() => void loadPolicies()}
              />
            )}
            {!policiesError && policies === null && <LoadingState />}
            {!policiesError && policies !== null && policies.length === 0 && (
              <p className="state-hint">
                {t("evaluation.gate.noPolicies")}{" "}
                <Link href="/evaluations/release-gates">{t("evaluation.gate.goPolicies")}</Link>
              </p>
            )}
            {canManageRelease && !policiesError && policies && policies.length > 0 && (
              <form
                className="eval-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  void runGate();
                }}
                noValidate
              >
                <label>
                  {t("evaluation.gate.policySelect")}
                  <Select
                    value={policyId}
                    onChange={setPolicyId}
                    options={[
                      { value: "", label: "—" },
                      ...policies.map((policy) => ({
                        value: policy.id,
                        label: `${policy.name} · ${t("evaluation.gates.ruleCount", { count: policy.policy_json.rules.length })}`,
                      })),
                    ]}
                  />
                </label>
                <InlineError error={gateError} fallback={t("errors.requestFailed")} />
                <div className="form-actions">
                  <button type="submit" className="button button-primary" disabled={runningGate || !policyId}>
                    {runningGate ? t("evaluation.gate.running") : t("evaluation.gate.run")}
                  </button>
                </div>
              </form>
            )}
            {decisionsError && (
              <ErrorState
                code={decisionsError.code}
                message={decisionsError.message || t("errors.loadEvaluation")}
                onRetry={() => void loadDecisions()}
              />
            )}
            {!decisionsError && decisionsLoaded && decisions.length === 0 && <EmptyState title={t("evaluation.gate.empty")} />}
            {!decisionsError && decisions.map((decision) => (
              <GateDecisionView
                key={decision.id}
                decision={decision}
                policy={policies?.find((p) => p.id === decision.policy_id) ?? null}
                candidateVersionHref={(() => {
                  const comparison = (comparisons ?? []).find((item) => item.id === decision.comparison_id);
                  if (!comparison) return null;
                  const candidate = variants.find((v) => v.id === comparison.candidate_variant_id);
                  return candidate?.agent_id
                    ? `/agents/${encodeURIComponent(candidate.agent_id)}/versions/${encodeURIComponent(candidate.agent_version_id)}`
                    : null;
                })()}
                candidatePlaygroundHref={(() => {
                  const comparison = (comparisons ?? []).find((item) => item.id === decision.comparison_id);
                  if (!comparison) return null;
                  const candidate = variants.find((v) => v.id === comparison.candidate_variant_id);
                  return candidate?.agent_id
                    ? `/agents/${encodeURIComponent(candidate.agent_id)}/playground?version=${encodeURIComponent(candidate.agent_version_id)}`
                    : null;
                })()}
              />
            ))}
          </>
        )}
      </Panel>
    </>
  );
}

export function MetricsView({
  payload,
  variantLabel,
  succeeded,
}: {
  payload: MetricSnapshotPayload;
  succeeded: boolean;
  variantLabel: (id: string) => string;
}) {
  const { t, formatNumber, locale } = useI18n();
  const variantEntries = Object.entries(payload.variants ?? {});

  function MetricRows({ metrics }: { metrics: MetricValueView[] }) {
    if (metrics.length === 0) return null;
    const showCoverage = metrics.some(m => executionMetricInfo(m.name, locale));
    const coverageLabel = locale === "zh-CN" ? "执行证据覆盖" : "Execution evidence coverage";
    return (
      <div className="data-table">
        <table>
          <thead>
            <tr>
              <th scope="col">{t("evaluation.metrics.columns.metric")}</th>
              <th scope="col">{t("evaluation.metrics.columns.status")}</th>
              <th scope="col">{t("evaluation.metrics.columns.value")}</th>
              {showCoverage && <th scope="col">{coverageLabel}</th>}
              <th scope="col">{t("evaluation.metrics.columns.samples")}</th>
            </tr>
          </thead>
          <tbody>
            {metrics
              .slice()
              .sort((a, b) => a.name.localeCompare(b.name))
              .map((metric) => (
                <tr key={metric.name} className={isDeprecated(metric) ? "deprecated-row" : undefined}>
                  <td data-label={t("evaluation.metrics.columns.metric")}>
                    <MetricName name={metric.name} />
                    {isDeprecated(metric) && <span className="deprecated-tag">{t("evaluation.metrics.deprecated")}</span>}
                  </td>
                  <td data-label={t("evaluation.metrics.columns.status")}>
                    <MetricStatus metric={metric} succeeded={succeeded} />
                  </td>
                  <td data-label={t("evaluation.metrics.columns.value")}>
                    <MetricReading metric={metric} />
                  </td>
                  {showCoverage && <td data-label={coverageLabel}>
                    {executionMetricInfo(metric.name, locale) ? <CoverageCell metric={metric} /> : "—"}
                  </td>}
                  <td data-label={t("evaluation.metrics.columns.samples")}>{t("evaluation.metrics.samples", { count: formatNumber(metric.sample_count) })}</td>
                </tr>
              ))}
          </tbody>
        </table>
      </div>
    );
  }

  function ReasonRows({ metrics }: { metrics: MetricValueView[] }) {
    const problematic = metrics.filter((m) => m.status !== "AVAILABLE" && m.reason);
    if (problematic.length === 0) return null;
    return (
      <div className="split-list">
        {problematic.map((metric) => (
          <div className="split-row" key={metric.name}>
            <span><code>{metric.name}</code></span>
            <span className="muted">{t("evaluation.metrics.reasonLabel")}: {metric.reason}</span>
          </div>
        ))}
      </div>
    );
  }

  const overall = narrowMetricGroup(payload.overall);

  return (
    <>
      <h3>{t("evaluation.metrics.overall")}</h3>
      <MetricRows metrics={overall.metrics} />
      <ReasonRows metrics={overall.metrics} />
      {Object.keys(overall.categories).length > 0 && (
        <>
          <h3>{t("evaluation.metrics.categories")}</h3>
          {Object.entries(overall.categories).map(([category, metrics]) => (
            <div key={category}>
              <p className="eyebrow">{category}</p>
              <MetricRows metrics={metrics} />
            </div>
          ))}
        </>
      )}
      <h3>{t("evaluation.metrics.byVariant")}</h3>
      {variantEntries.length === 0 && <EmptyState title={t("evaluation.comparison.empty")} />}
      {variantEntries.map(([variantId, node]) => {
        const group = narrowMetricGroup(node);
        return (
          <div key={variantId}>
            <p className="eyebrow">{variantLabel(variantId)}</p>
            <MetricRows metrics={group.metrics} />
            {Object.entries(group.categories).map(([category, metrics]) => (
              <div key={category}>
                <p className="state-hint">{category}</p>
                <MetricRows metrics={metrics} />
              </div>
            ))}
          </div>
        );
      })}
      <TechnicalDetails
        summary={t("evaluation.metrics.snapshotHashes")}
        value={{
          snapshot_id: payload.snapshot_id,
          evaluator_manifest_hash: payload.evaluator_manifest_hash,
          case_result_set_hash: payload.case_result_set_hash,
          metrics_hash: payload.metrics_hash,
        }}
      />
    </>
  );
}

export function ComparisonView({
  comparison,
  variantLabel,
  succeeded,
}: {
  comparison: EvaluationComparison;
  succeeded: boolean;
  variantLabel: (id: string) => string;
}) {
  const { t, locale } = useI18n();
  return (
    <div className="comparison-detail">
      <p className="comparison-variant-line">
        <strong>{variantLabel(comparison.baseline_variant_id)}</strong>
        {" → "}
        <strong>{variantLabel(comparison.candidate_variant_id)}</strong>
        <StatusBadge status={comparison.status} tone={comparisonTone(comparison, succeeded, locale)} />
      </p>
      <div className="data-table">
        <table>
          <thead>
            <tr>
              <th scope="col">{t("evaluation.comparison.metricColumns.metric")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.baseline")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.candidate")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.direction")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.delta")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.relativeDelta")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.pairs")}</th>
              <th scope="col">{t("evaluation.comparison.metricColumns.status")}</th>
            </tr>
          </thead>
          <tbody>
            {comparableMetricEntries(comparison).map(([name, paired]) => (
              <PairedMetricRow key={name} name={name} paired={paired} succeeded={succeeded} />
            ))}
          </tbody>
        </table>
      </div>
      <TechnicalDetails
        summary={t("evaluation.comparison.hashes")}
        value={{
          metric_snapshot_hash: comparison.metric_snapshot_hash,
          baseline_variant_hash: comparison.baseline_variant_hash,
          candidate_variant_hash: comparison.candidate_variant_hash,
          evaluator_manifest_hash: comparison.evaluator_manifest_hash,
          comparison_hash: comparison.comparison_hash,
          missing_pairs: comparison.missing_pairs,
          paired_pairs: comparison.paired_pairs,
        }}
      />
    </div>
  );
}

function PairedMetricRow({ name, paired, succeeded }: {
  name: string; paired: PairedMetricView; succeeded: boolean;
}) {
  const { t, formatPercent, locale } = useI18n();
  const outcome = executionMetricInfo(name, locale);
  const unavailable = outcome && (
    !["COMPLETE", "INCOMPLETE"].includes(paired.status) ||
    !Number.isSafeInteger(paired.applicable_pairs) || paired.applicable_pairs <= 0 ||
    executionScore(paired.baseline) === "—" || executionScore(paired.candidate) === "—"
  );
  const directionKey =
    paired.direction === "HIGHER_IS_BETTER" || paired.direction === "LOWER_IS_BETTER"
      ? paired.direction
      : "UNKNOWN";
  const delta =
    unavailable || paired.absolute_delta === null || paired.absolute_delta === undefined
      ? "—"
      : String(paired.absolute_delta);
  const relative =
    unavailable || paired.relative_delta === null || paired.relative_delta === undefined
      ? t("evaluation.comparison.notAvailable")
      : formatPercent(paired.relative_delta);
  return (
    <tr>
      <td data-label={t("evaluation.comparison.metricColumns.metric")}>
        <MetricName name={name} />
        {outcome && <div className="state-hint">{locale === "zh-CN"
          ? "同次运行的变体对比 · 按题等权宏平均" : "Variants in this run · Item macro-average"}</div>}
      </td>
      <td data-label={t("evaluation.comparison.metricColumns.baseline")}><MetricReading metric={paired.baseline} paired /></td>
      <td data-label={t("evaluation.comparison.metricColumns.candidate")}><MetricReading metric={paired.candidate} paired /></td>
      <td data-label={t("evaluation.comparison.metricColumns.direction")}>{t(`evaluation.metrics.direction.${directionKey}` as never)}</td>
      <td data-label={t("evaluation.comparison.metricColumns.delta")}>{delta}</td>
      <td data-label={t("evaluation.comparison.metricColumns.relativeDelta")}>{relative}</td>
      <td data-label={t("evaluation.comparison.metricColumns.pairs")}>
        {unavailable ? "—" :
          t("evaluation.comparison.winsTiesLosses", {
            wins: paired.paired_win,
            ties: paired.paired_tie,
            losses: paired.paired_loss,
          })}
      </td>
      <td data-label={t("evaluation.comparison.metricColumns.status")}>
        <StatusBadge status={unavailable && paired.status === "COMPLETE" ? "UNKNOWN" : paired.status}
          tone={!succeeded || unavailable ? "neutral" :
          outcome && paired.status === "COMPLETE" ? "info" : undefined} />
      </td>
    </tr>
  );
}

function AblationView({
  ablation,
  variantLabel,
}: {
  ablation: EvaluationAblation;
  variantLabel: (id: string) => string;
}) {
  const { t } = useI18n();
  const snapshotChanged = ablation.changed_paths.includes("effective_knowledge_snapshots");
  return (
    <div className="ablation-view">
      <p className="comparison-variant-line">
        <strong>{variantLabel(ablation.baseline_variant_id)}</strong>
        {" → "}
        <strong>{variantLabel(ablation.candidate_variant_id)}</strong>
      </p>
      <p className="state-title">
        {t("evaluation.ablation.factorTitle")}: <StatusBadge status={ablation.factor} />
      </p>
      <p className="state-hint">{t(`evaluation.ablation.factorExplanations.${ablation.factor}` as never)}</p>
      {snapshotChanged && <p className="inline-notice">{t("evaluation.ablation.effectiveSnapshotNotice")}</p>}
      {ablation.changed_paths.length > 0 && (
        <div className="split-list">
          <p className="eyebrow">{t("evaluation.ablation.changedPaths")}</p>
          {ablation.changed_paths.map((path) => (
            <div className="split-row" key={path}>
              <code>{path}</code>
            </div>
          ))}
        </div>
      )}
      <TechnicalDetails
        summary={t("evaluation.ablation.hashes")}
        value={{
          baseline_factor_hash: ablation.baseline_factor_hash,
          candidate_factor_hash: ablation.candidate_factor_hash,
          analysis_hash: ablation.analysis_hash,
        }}
      />
    </div>
  );
}

function gateReasonExplanation(reason: string | null | undefined, locale: string): string | null {
  const explanations: Record<string, [string, string]> = {
    incomplete_paired_repetitions: ["部分重复执行缺少可配对的任务评分，门禁无法判定。", "Some repetitions lack matched task scores, so the gate is inconclusive."],
    insufficient_pairs: ["可配对样本数不足，无法作出可靠门禁判断。", "Too few paired cases to support a reliable gate decision."],
    insufficient_complete_cases: ["完整重复覆盖的 case 不足，缺失样本不能按失败或成功补齐。", "Too few cases have complete repetition coverage; missing trials cannot be filled as successes or failures."],
    degenerate_interval: ["统计区间上下界重合，不能据此宣称稳定或门禁通过。", "The interval bounds coincide; this does not establish stability or a passing gate."],
    paired_interval_unavailable: ["配对区间不可用，不能把缺失区间当作零差异。", "The paired interval is unavailable; a missing interval is not a zero difference."],
    comparison_incomplete: ["对比覆盖不完整，缺失配对不能当作已通过。", "Comparison coverage is incomplete; missing pairs do not count as passing evidence."],
  };
  const explanation = reason ? explanations[reason] : undefined;
  return explanation ? explanation[locale === "zh-CN" ? 0 : 1] : null;
}

function GateDecisionView({
  decision,
  policy,
  candidateVersionHref,
  candidatePlaygroundHref,
}: {
  decision: ReleaseGateDecision;
  policy: ReleaseGatePolicy | null;
  /** Where the candidate variant's agent lives; null when it cannot be resolved. */
  candidateVersionHref: string | null;
  candidatePlaygroundHref: string | null;
}) {
  const { t, statusLabel, formatDateTime, locale } = useI18n();
  return (
    <article className="gate-decision">
      <div className="gate-decision-header">
        <StatusBadge status={decision.status} />
        <div>
          <strong>{policy?.name ?? t("evaluation.gate.policySelect")}</strong>
          <span className="state-hint"> · {formatDateTime(decision.created_at)}</span>
        </div>
      </div>
      <TechnicalDetails value={{ policy_id: decision.policy_id }} />
      {(candidateVersionHref || candidatePlaygroundHref) && (
        <div className="form-actions">
          {/* The gate verdict should lead to the exact immutable version that
              was evaluated, so the next step cannot drift to another candidate. */}
          {decision.status === "PASS" && candidatePlaygroundHref ? (
            <Link className="button button-primary" href={candidatePlaygroundHref}>
              {t("evaluation.gate.testPassedVersion")}
            </Link>
          ) : candidateVersionHref ? (
            <Link className="button button-ghost" href={candidateVersionHref}>
              {t("evaluation.gate.goCandidate")}
            </Link>
          ) : null}
        </div>
      )}
      <div className="data-table">
        <table>
          <thead>
            <tr>
              <th scope="col">{t("evaluation.gate.ruleColumns.metric")}</th>
              <th scope="col">{t("evaluation.gate.ruleColumns.rule")}</th>
              <th scope="col">{t("evaluation.gate.ruleColumns.baseline")}</th>
              <th scope="col">{t("evaluation.gate.ruleColumns.candidate")}</th>
              <th scope="col">{t("evaluation.gate.ruleColumns.result")}</th>
              <th scope="col">{t("evaluation.gate.ruleColumns.reason")}</th>
            </tr>
          </thead>
          <tbody>
            {decision.rule_results.map((result) => (
              <tr key={result.metric + result.rule}>
                <td data-label={t("evaluation.gate.ruleColumns.metric")}><code>{result.metric}</code></td>
                <td data-label={t("evaluation.gate.ruleColumns.rule")}>{result.rule}</td>
                <td data-label={t("evaluation.gate.ruleColumns.baseline")}>
                  {result.baseline === null || result.baseline === undefined ? "—" : String(result.baseline)}
                </td>
                <td data-label={t("evaluation.gate.ruleColumns.candidate")}>
                  {result.candidate === null || result.candidate === undefined ? "—" : String(result.candidate)}
                </td>
                <td data-label={t("evaluation.gate.ruleColumns.result")}>
                  <StatusBadge status={result.status} />
                </td>
                <td data-label={t("evaluation.gate.ruleColumns.reason")} className="muted">
                  {result.reason ? (
                    <>
                      <p className="state-hint">{gateReasonExplanation(result.reason, locale) || statusLabel(result.status)}</p>
                      <TechnicalDetails value={{ reason: result.reason }} />
                    </>
                  ) : "—"}
                  {result.status === "PASS" && result.reason === "compensated_tradeoff" && (
                    <span className="inline-notice">{t("evaluation.gate.compensation.passedNotice")}</span>
                  )}
                  {result.compensation && (
                    <span className="state-hint">
                      {t("evaluation.gate.compensation.title")}: <code>{result.compensation.metric}</code> ·{" "}
                      {t("evaluation.gate.compensation.gain")}: {result.compensation.gain ?? "—"}
                    </span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {decision.reasons.length > 0 && (
        <p className="state-hint">
          {t("evaluation.gate.reasons")}: {decision.reasons.join(", ")}
          {decision.reasons.map((reason) => gateReasonExplanation(reason, locale)).filter(Boolean).map((explanation, index) => (
            <span className="state-hint" key={index}> · {explanation}</span>
          ))}
        </p>
      )}
      <TechnicalDetails
        summary={t("evaluation.gate.rawReasons")}
        value={{ reasons: decision.reasons, comparison_hash: decision.comparison_hash, policy_hash: decision.policy_hash, decision_hash: decision.decision_hash }}
      />
    </article>
  );
}

// ---------- Per-case results (failure drill-down) ----------

const CASE_RESULT_STATUSES = ["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"];
const CASE_RESULTS_PAGE_SIZE = 50;

type CaseResultsState =
  | { kind: "loading" }
  | { kind: "ready" }
  | { kind: "error"; error: ApiError };

/** One experiment run's per-case executions, filterable by case status. */
export function RunCaseResults({
  input,
  runId,
  variants,
}: {
  input: AuthInput;
  runId: string;
  variants: EvaluationExperimentVariant[];
}) {
  const { t, statusLabel, formatCount, formatDurationMs, formatCurrencyAmount, errorText } = useI18n();
  const [statusFilter, setStatusFilter] = useState("");
  const [items, setItems] = useState<EvaluationCaseResult[]>([]);
  const [total, setTotal] = useState(0);
  const [state, setState] = useState<CaseResultsState>({ kind: "loading" });
  const [loadingMore, setLoadingMore] = useState(false);
  const generationRef = useRef(0);
  const activeSessionRef = useRef(input.sessionId);
  activeSessionRef.current = input.sessionId;
  const activeRunRef = useRef(runId);
  activeRunRef.current = runId;
  const variantLabel = useCallback(
    (id: string) => variants.find((variant) => variant.id === id)?.label ?? t("common.unknown"),
    [variants],
  );
  // A case's PENDING means "not executed yet". The shared status label for
  // PENDING is the approval domain's 「待审批」, which would read as if an
  // approval were waiting for the reader -- the one thing it must not say.
  const caseStatusLabel = useCallback(
    (status: string) =>
      status === "PENDING" ? t("evaluation.run.caseResults.statusPending") : statusLabel(status),
    [t, statusLabel],
  );

  const isCurrent = (requestSessionId: number, requestRunId: string, generation: number) =>
    activeSessionRef.current === requestSessionId &&
    activeRunRef.current === requestRunId &&
    generationRef.current === generation;

  const loadFirstPage = useCallback(
    async (status: string) => {
      const generation = (generationRef.current += 1);
      const requestSessionId = activeSessionRef.current;
      const requestRunId = activeRunRef.current;
      setState({ kind: "loading" });
      try {
        const result = await listExperimentRunCaseResults(
          { workspaceId: input.workspaceId, accessToken: input.accessToken },
          requestRunId,
          { status: status || undefined, limit: CASE_RESULTS_PAGE_SIZE, offset: 0 },
        );
        if (!isCurrent(requestSessionId, requestRunId, generation)) return;
        setTotal(result.total);
        setItems(uniqueById(result.items));
        setState({ kind: "ready" });
      } catch (caught) {
        if (!isCurrent(requestSessionId, requestRunId, generation)) return;
        setState({ kind: "error", error: toApiError(caught, "") });
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [input.workspaceId, input.accessToken],
  );

  useEffect(() => {
    void loadFirstPage(statusFilter);
  }, [statusFilter, loadFirstPage]);

  const loadMore = useCallback(async () => {
    const generation = (generationRef.current += 1);
    const requestSessionId = activeSessionRef.current;
    const requestRunId = activeRunRef.current;
    setLoadingMore(true);
    try {
      const result = await listExperimentRunCaseResults(
        { workspaceId: input.workspaceId, accessToken: input.accessToken },
        requestRunId,
        { status: statusFilter || undefined, limit: CASE_RESULTS_PAGE_SIZE, offset: items.length },
      );
      if (!isCurrent(requestSessionId, requestRunId, generation)) return;
      setTotal(result.total);
      setItems((current) => uniqueById([...current, ...result.items]));
    } catch {
      // A failed extra page keeps the rows already shown; retry via the button.
    } finally {
      setLoadingMore(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [input.workspaceId, input.accessToken, statusFilter, items.length]);

  return (
    <Panel
      title={t("evaluation.run.caseResults.title")}
      actions={
        <>
          <button
            type="button"
            className="button button-ghost"
            onClick={() => void loadFirstPage(statusFilter)}
          >
            {t("common.refresh")}
          </button>
          <label className="state-hint">
            {t("evaluation.run.caseResults.filterLabel")}{" "}
            <Select
              value={statusFilter}
              onChange={setStatusFilter}
              options={[
                { value: "", label: t("evaluation.run.caseResults.filterAll") },
                ...CASE_RESULT_STATUSES.map((status) => ({ value: status, label: caseStatusLabel(status) })),
              ]}
            />
          </label>
        </>
      }
    >
      {state.kind === "error" ? (
        <ErrorState
          code={state.error.code}
          message={state.error.message || t("errors.loadEvaluation")}
          onRetry={() => void loadFirstPage(statusFilter)}
        />
      ) : state.kind === "loading" ? (
        <LoadingState />
      ) : items.length === 0 ? (
        <EmptyState
          title={t("evaluation.run.caseResults.empty")}
          hint={t("evaluation.run.caseResults.emptyHint")}
        />
      ) : (
        <>
          <p className="state-hint">{t("evaluation.run.caseResults.total", { count: formatCount(total) })}</p>
          <div className="data-table">
            <table>
              <thead>
                <tr>
                  <th scope="col">{t("evaluation.run.caseResults.columnCase")}</th>
                  <th scope="col">{t("evaluation.run.caseResults.columnStatus")}</th>
                  <th scope="col">{t("evaluation.run.caseResults.columnVariant")}</th>
                  <th scope="col">{t("evaluation.run.caseResults.columnRepetition")}</th>
                  <th className="numeric-cell" scope="col">{t("evaluation.run.caseResults.columnLatency")}</th>
                  <th className="numeric-cell" scope="col">{t("evaluation.run.caseResults.columnTokens")}</th>
                  <th scope="col">{t("evaluation.run.caseResults.columnFailure")}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item, index) => (
                  <tr key={item.id}>
                    <td className="tight-cell" data-label={t("evaluation.run.caseResults.columnCase")}>
                      {t("evaluation.run.caseResults.columnCase")} {formatCount(index + 1)}
                      <TechnicalDetails value={{ case_execution_key: item.case_execution_key }} />
                    </td>
                    <td data-label={t("evaluation.run.caseResults.columnStatus")}>
                      <StatusBadge status={item.status} label={caseStatusLabel(item.status)} />
                    </td>
                    <td className="tight-cell" data-label={t("evaluation.run.caseResults.columnVariant")}>
                      {variantLabel(item.experiment_variant_id)}
                    </td>
                    <td className="numeric-cell" data-label={t("evaluation.run.caseResults.columnRepetition")}>
                      {item.repetition_index + 1}
                    </td>
                    <td className="numeric-cell" data-label={t("evaluation.run.caseResults.columnLatency")}>
                      {item.latency_ms === null ? "—" : formatDurationMs(item.latency_ms)}
                    </td>
                    <td className="numeric-cell" data-label={t("evaluation.run.caseResults.columnTokens")}>
                      {item.total_tokens === null ? "—" : formatCount(item.total_tokens)}
                    </td>
                    <td data-label={t("evaluation.run.caseResults.columnFailure")}>
                      {item.failure_code ? (
                        <div className="diagnostic-note">
                          <p>{item.safe_failure_message || errorText(item.failure_code, t("errors.requestFailed"))}</p>
                          <TechnicalDetails value={{ failure_code: item.failure_code }} />
                          {item.agent_run_id && (
                            <Link href={`/runs/${encodeURIComponent(item.agent_run_id)}`}>
                              {t("evaluation.run.caseResults.openAgentRun")}
                            </Link>
                          )}
                        </div>
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {items.length < total && (
            <div className="form-actions">
              <button type="button" className="button button-ghost" onClick={() => void loadMore()} disabled={loadingMore}>
                {loadingMore ? t("common.loading") : t("evaluation.run.caseResults.loadMore")}
              </button>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}
