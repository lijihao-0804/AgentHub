"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import HashValue, { InlineConfirm } from "@/components/evaluation/hash-value";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  AgentSummary,
  AgentVersionSummary,
  EvaluationExperimentDetail,
  PricingSnapshot,
  addExperimentVariant,
  finalizeExperiment,
  getExperiment,
  listAgentVersions,
  listAgents,
  listExperimentRuns,
  listPricingSnapshots,
  startExperimentRun,
  EvaluationExperimentRun,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

export default function ExperimentDetailClient({ experimentId }: { experimentId: string }) {
  const { t, statusLabel, purposeLabel, formatDateTime, formatNumber } = useI18n();
  const router = useRouter();
  const { workspaceId, accessToken, connected, sessionId, permissions } = useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const canRun = permissions?.includes("evaluation_run") === true;
  const [experiment, setExperiment] = useState<EvaluationExperimentDetail | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [pricing, setPricing] = useState<PricingSnapshot[]>([]);
  const [agentsError, setAgentsError] = useState<ApiError | null>(null);
  const [pricingError, setPricingError] = useState<ApiError | null>(null);
  const [agentsLoading, setAgentsLoading] = useState(false);
  const [pricingLoading, setPricingLoading] = useState(false);

  const [showVariantForm, setShowVariantForm] = useState(false);
  const [agents, setAgents] = useState<AgentSummary[]>([]);
  const [agentId, setAgentId] = useState("");
  const [agentVersions, setAgentVersions] = useState<AgentVersionSummary[]>([]);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [versionsError, setVersionsError] = useState<ApiError | null>(null);
  const [agentVersionId, setAgentVersionId] = useState("");
  const [label, setLabel] = useState("");
  const [pricingId, setPricingId] = useState("");
  const [ordinal, setOrdinal] = useState("0");
  const [metadataText, setMetadataText] = useState("");
  const [variantError, setVariantError] = useState<ApiError | null>(null);
  // Kept apart from variantError: "this form is not filled in right" is not
  // the same thing as "the server rejected this", and only the latter
  // carries an error code worth showing.
  const [variantInvalid, setVariantInvalid] = useState<string | null>(null);
  const [addingVariant, setAddingVariant] = useState(false);

  const [showFinalizeConfirm, setShowFinalizeConfirm] = useState(false);
  const [finalizing, setFinalizing] = useState(false);
  const [finalizeError, setFinalizeError] = useState<ApiError | null>(null);

  const [startingRun, setStartingRun] = useState(false);
  const [startRunError, setStartRunError] = useState<ApiError | null>(null);
  const activeSessionRef = useRef(sessionId);
  const versionsRequestGenerationRef = useRef(0);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setExperiment(null);
    setError(null);
    setLoading(false);
    setLoaded(false);
    setPricing([]);
    setAgents([]);
    setAgentsError(null);
    setPricingError(null);
    setAgentsLoading(false);
    setPricingLoading(false);
    setShowVariantForm(false);
    setAgentId("");
    setAgentVersions([]);
    setVersionsLoading(false);
    setVersionsError(null);
    setAgentVersionId("");
    setLabel("");
    setPricingId("");
    setOrdinal("0");
    setMetadataText("");
    setVariantError(null);
    setAddingVariant(false);
    setShowFinalizeConfirm(false);
    setFinalizeError(null);
    setFinalizing(false);
    setStartRunError(null);
    setStartingRun(false);
  }, [sessionId]);

  const input = { workspaceId, accessToken };

  // Run history for this experiment: without it, a run started and left
  // behind (or a lost run id) is unreachable. Draft experiments have no runs.
  const runsView = useWorkspaceData<EvaluationExperimentRun[]>(
    (auth) => listExperimentRuns(auth, experimentId),
    `experiment-runs:${experimentId}`,
    { enabled: connected && experiment !== null && experiment.status !== "DRAFT" },
  );

  const load = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    try {
      const nextExperiment = await getExperiment(input, experimentId);
      if (activeSessionRef.current !== requestSessionId) return;
      setExperiment(nextExperiment);
      setLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, experimentId, sessionId]);

  useEffect(() => {
    if (connected && !loaded) void load();
  }, [connected, loaded, load]);

  const loadAgents = useCallback(async () => {
    if (!connected) return;
    const requestSessionId = sessionId;
    setAgentsLoading(true);
    setAgentsError(null);
    try {
      const nextAgents = await listAgents(input);
      if (activeSessionRef.current !== requestSessionId) return;
      setAgents(nextAgents);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setAgentsError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setAgentsLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  const loadPricing = useCallback(async () => {
    if (!connected) return;
    const requestSessionId = sessionId;
    setPricingLoading(true);
    setPricingError(null);
    try {
      const nextPricing = await listPricingSnapshots(input);
      if (activeSessionRef.current !== requestSessionId) return;
      setPricing(nextPricing);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setPricingError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setPricingLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  useEffect(() => {
    void loadAgents();
    void loadPricing();
  }, [loadAgents, loadPricing]);

  const loadAgentVersions = useCallback(async () => {
    const requestGeneration = versionsRequestGenerationRef.current + 1;
    versionsRequestGenerationRef.current = requestGeneration;
    if (!agentId) {
      setAgentVersions([]);
      setAgentVersionId("");
      setVersionsError(null);
      setVersionsLoading(false);
      return;
    }
    const requestSessionId = sessionId;
    const isCurrentRequest = () =>
      activeSessionRef.current === requestSessionId && versionsRequestGenerationRef.current === requestGeneration;
    setVersionsLoading(true);
    setVersionsError(null);
    setAgentVersionId("");
    try {
      const nextVersions = await listAgentVersions(input, agentId);
      if (!isCurrentRequest()) return;
      setAgentVersions(nextVersions);
    } catch (caught) {
      if (isCurrentRequest()) setVersionsError(toApiError(caught, ""));
    } finally {
      if (isCurrentRequest()) setVersionsLoading(false);
    }
  }, [connected, workspaceId, accessToken, agentId, sessionId]);

  useEffect(() => {
    void loadAgentVersions();
  }, [loadAgentVersions]);

  const pricingName = (id: string) => pricing.find((p) => p.id === id)?.name ?? null;

  async function submitVariant(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canManage) return;
    setVariantError(null);
    setVariantInvalid(null);
    if (!label.trim() || !agentVersionId || !pricingId) return;
    const requestSessionId = sessionId;
    let metadata: Record<string, unknown> = {};
    if (metadataText.trim()) {
      try {
        metadata = JSON.parse(metadataText) as Record<string, unknown>;
      } catch {
        setVariantInvalid(t("evaluation.experiment.variants.invalidMetadata"));
        return;
      }
    }
    setAddingVariant(true);
    try {
      await addExperimentVariant(input, experimentId, {
        label: label.trim(),
        agent_version_id: agentVersionId,
        pricing_snapshot_id: pricingId,
        ordinal: Number(ordinal) || 0,
        variant_metadata: metadata,
      });
      if (activeSessionRef.current !== requestSessionId) return;
      setLabel("");
      setMetadataText("");
      setShowVariantForm(false);
      await load();
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setVariantError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setAddingVariant(false);
    }
  }

  async function finalize() {
    if (!canManage) return;
    setFinalizeError(null);
    const requestSessionId = sessionId;
    setFinalizing(true);
    try {
      const nextExperiment = await finalizeExperiment(input, experimentId);
      if (activeSessionRef.current !== requestSessionId) return;
      setExperiment(nextExperiment);
      setShowFinalizeConfirm(false);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setFinalizeError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setFinalizing(false);
    }
  }

  async function startRun() {
    if (!canRun) return;
    setStartRunError(null);
    const requestSessionId = sessionId;
    setStartingRun(true);
    try {
      const run = await startExperimentRun(input, experimentId);
      if (activeSessionRef.current !== requestSessionId) return;
      router.push(`/evaluations/runs/${encodeURIComponent(run.id)}`);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) {
        setStartRunError(apiError);
        setStartingRun(false);
      }
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page evaluation-data-page">
        <header className="page-header">
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  const isDraft = experiment?.status === "DRAFT";

  return (
    <div className="page operations-page evaluation-data-page">
      <header className="page-header">
        <h1>
          {experiment?.name ?? ""}{" "}
          {experiment && <StatusBadge status={experiment.status} />}
          {experiment && !isDraft && <span className="immutable-tag">{t("evaluation.immutable")}</span>}
        </h1>
      </header>

      {error && (
        <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void load()} />
      )}
      {loading && !experiment && !error && <LoadingState />}
      {loaded && !experiment && !error && (
        <EmptyState title={t("evaluation.experiment.notFound")} hint={t("evaluation.experiment.notFoundHint")} />
      )}

      {experiment && (
        <>
          <div className="evaluation-summary-frame">
            <Panel ariaLabel={t("evaluation.experiment.eyebrow")}>
              <dl className="evaluation-facts">
                <div>
                  <dt>{t("evaluation.experiment.facts.status")}</dt>
                  <dd><StatusBadge status={experiment.status} /></dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.split")}</dt>
                  <dd>{experiment.split}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.purpose")}</dt>
                  <dd>{purposeLabel(experiment.purpose)}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.repetitions")}</dt>
                  <dd>{experiment.repetitions}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.schemaVersion")}</dt>
                  <dd>{experiment.dataset_schema_version}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.holdoutExposureCount")}</dt>
                  <dd>{experiment.holdout_exposure_count ?? "—"}</dd>
                </div>
                {experiment.split === "HOLDOUT" ? (
                  <>
                    <div>
                      <dt>{t("evaluation.experiment.facts.holdoutSharedLimit")}</dt>
                      <dd>
                        {experiment.shared_holdout_budget?.max_exposures
                          ?? t("evaluation.experiment.facts.holdoutNotFrozen")}
                      </dd>
                    </div>
                    <div>
                      <dt>{t("evaluation.experiment.facts.holdoutRemaining")}</dt>
                      <dd>{experiment.shared_holdout_budget?.remaining_exposures ?? "—"}</dd>
                    </div>
                  </>
                ) : null}
                <div>
                  <dt>{t("evaluation.experiment.facts.buildSha")}</dt>
                  <dd><code>{experiment.build_sha.slice(0, 12)}</code></dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.datasetHash")}</dt>
                  <dd><HashValue value={experiment.dataset_content_hash} label={t("evaluation.experiment.facts.datasetHash")} /></dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.datasetVersion")}</dt>
                  <dd>
                    <Link href={`/evaluations/datasets/${encodeURIComponent(experiment.dataset_id)}/versions/${encodeURIComponent(experiment.dataset_version_id)}`}>
                      {t("evaluation.experiment.facts.openDatasetVersion")}
                    </Link>
                  </dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.specHash")}</dt>
                  <dd>{experiment.spec_hash ? <HashValue value={experiment.spec_hash} label={t("evaluation.experiment.facts.specHash")} /> : "—"}</dd>
                </div>
                <div>
                  <dt>{t("evaluation.experiment.facts.createdAt")}</dt>
                  <dd>{formatDateTime(experiment.created_at)}</dd>
                </div>
              </dl>
              {experiment.split === "HOLDOUT" ? (
                <p className="state-hint">{t("evaluation.experiment.facts.holdoutFreezeNotice")}</p>
              ) : null}
              <p className="state-hint">
                {isDraft ? t("evaluation.experiment.draftNotice") : t("evaluation.experiment.readyNotice")}
              </p>
              {experiment.description && <p className="state-hint">{experiment.description}</p>}

              <div className="form-actions">
                {canManage && isDraft && !showFinalizeConfirm && (
                  <button
                    type="button"
                    className="button button-primary"
                    onClick={() => setShowFinalizeConfirm(true)}
                    disabled={experiment.variants.length === 0}
                  >
                    {t("evaluation.experiment.finalize")}
                  </button>
                )}
                {canRun && !isDraft && (
                  <button type="button" className="button button-primary" onClick={() => void startRun()} disabled={startingRun}>
                    {startingRun ? t("evaluation.experiment.starting") : t("evaluation.experiment.startRun")}
                  </button>
                )}
              </div>
              {canManage && showFinalizeConfirm && (
                <InlineConfirm
                  title={t("evaluation.experiment.finalizeConfirmTitle")}
                  text={t("evaluation.experiment.finalizeConfirmText")}
                  confirmLabel={t("evaluation.experiment.finalize")}
                  pendingLabel={t("evaluation.experiment.finalizing")}
                  cancelLabel={t("evaluation.experiment.cancel")}
                  onConfirm={() => void finalize()}
                  onCancel={() => setShowFinalizeConfirm(false)}
                  pending={finalizing}
                />
              )}
              <InlineError error={finalizeError} fallback={t("errors.requestFailed")} />
              <InlineError error={startRunError} fallback={t("errors.requestFailed")} />
            </Panel>
          </div>

          {!isDraft && (
            <Panel
              title={t("evaluation.experiment.runs.title")}
              actions={
                <span className="state-hint">
                  {t("evaluation.experiment.runs.count", { count: runsView.data?.length ?? 0 })}
                </span>
              }
            >
              {runsView.error ? (
                <ErrorState
                  code={runsView.error.code}
                  message={runsView.error.message || t("errors.loadEvaluation")}
                  onRetry={runsView.reload}
                />
              ) : !runsView.loaded ? (
                <LoadingState />
              ) : (runsView.data?.length ?? 0) === 0 ? (
                <EmptyState
                  title={t("evaluation.experiment.runs.empty")}
                  hint={t("evaluation.experiment.runs.emptyHint")}
                />
              ) : (
                <div className="data-table">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">{t("evaluation.experiment.runs.columnRun")}</th>
                        <th scope="col">{t("evaluation.experiment.runs.columnStatus")}</th>
                        <th scope="col">{t("evaluation.experiment.runs.columnHoldout")}</th>
                        <th scope="col">{t("evaluation.experiment.runs.columnCreated")}</th>
                        <th scope="col">{t("evaluation.experiment.runs.columnFailure")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(runsView.data ?? []).map((run) => (
                        <tr key={run.id}>
                          <td className="tight-cell" data-label={t("evaluation.experiment.runs.columnRun")}>
                            <Link href={`/evaluations/runs/${encodeURIComponent(run.id)}`}>
                              <code title={run.id}>{run.id.slice(0, 8)}…</code>
                            </Link>
                          </td>
                          <td data-label={t("evaluation.experiment.runs.columnStatus")}>
                            <StatusBadge status={run.status} />
                          </td>
                          <td className="tight-cell" data-label={t("evaluation.experiment.runs.columnHoldout")}>
                            {run.holdout_exposure_index ?? "—"}
                          </td>
                          <td className="tight-cell" data-label={t("evaluation.experiment.runs.columnCreated")}>
                            {formatDateTime(run.created_at)}
                          </td>
                          <td className="tight-cell" data-label={t("evaluation.experiment.runs.columnFailure")}>
                            {run.failure_code ? <code>{run.failure_code}</code> : "—"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Panel>
          )}

          <Panel
            title={t("evaluation.experiment.variants.title")}
            actions={
              canManage && isDraft && (
                <button type="button" className="button button-ghost" onClick={() => setShowVariantForm((v) => !v)}>
                  {t("evaluation.experiment.variants.addVariant")}
                </button>
              )
            }
          >
            {canManage && showVariantForm && (
              <form className="eval-form" onSubmit={submitVariant} noValidate>
                <div className="eval-form-title">{t("evaluation.experiment.variants.formTitle")}</div>
                <div className="form-grid">
                  <label>
                    {t("evaluation.experiment.variants.labels.label")}
                    <input required value={label} onChange={(e) => setLabel(e.target.value)} spellCheck={false} />
                  </label>
                  <label>
                    {t("evaluation.experiment.variants.labels.agent")}
                    {agentsError ? (
                      <ErrorState
                        code={agentsError.code}
                        message={agentsError.message || t("errors.loadEvaluation")}
                        onRetry={() => void loadAgents()}
                      />
                    ) : agentsLoading ? (
                      <span className="state-hint">{t("evaluation.experiment.variants.agentSelectorLoading")}</span>
                    ) : agents.length === 0 ? (
                      <span className="state-hint">{t("evaluation.experiment.variants.noAgents")}</span>
                    ) : (
                      <Select
                        value={agentId}
                        onChange={setAgentId}
                        placeholder={t("evaluation.experiment.variants.selectAgent")}
                        options={agents.map((agent) => ({ value: agent.id, label: agent.name }))}
                      />
                    )}
                  </label>
                  <label>
                    {t("evaluation.experiment.variants.labels.version")}
                    {versionsError ? (
                      <ErrorState
                        code={versionsError.code}
                        message={versionsError.message || t("errors.loadEvaluation")}
                        onRetry={() => void loadAgentVersions()}
                      />
                    ) : versionsLoading ? (
                      <span className="state-hint">{t("evaluation.experiment.variants.versionSelectorLoading")}</span>
                    ) : (
                      <Select
                        value={agentVersionId}
                        onChange={setAgentVersionId}
                        disabled={!agentId}
                        placeholder={t("evaluation.experiment.variants.selectVersion")}
                        options={agentVersions.map((version) => ({
                          value: version.id,
                          label: `v${version.version_number} · ${version.resolved_spec_hash.slice(0, 8)}…`,
                        }))}
                      />
                    )}
                  </label>
                  <label>
                    {t("evaluation.experiment.variants.labels.pricingSnapshot")}
                    {pricingError ? (
                      <ErrorState
                        code={pricingError.code}
                        message={pricingError.message || t("errors.loadEvaluation")}
                        onRetry={() => void loadPricing()}
                      />
                    ) : pricingLoading ? (
                      <span className="state-hint">{t("common.loading")}</span>
                    ) : (
                      <Select
                        value={pricingId}
                        onChange={setPricingId}
                        placeholder={t("evaluation.experiment.variants.selectPricing")}
                        options={pricing.map((snapshot) => ({
                          value: snapshot.id,
                          label: `${snapshot.name} · ${snapshot.provider}/${snapshot.model} · ${snapshot.currency}`,
                        }))}
                      />
                    )}
                    {!pricingLoading && !pricingError && pricing.length === 0 && (
                      <Link className="button button-ghost" href="/evaluations/pricing">
                        {t("evaluation.experiment.variants.goPricing")}
                      </Link>
                    )}
                  </label>
                  <label>
                    {t("evaluation.experiment.variants.labels.ordinal")}
                    <input type="number" min={0} max={4} value={ordinal} onChange={(e) => setOrdinal(e.target.value)} />
                  </label>
                  <label>
                    {t("evaluation.experiment.variants.labels.metadata")}
                    <textarea
                      rows={2}
                      value={metadataText}
                      onChange={(e) => setMetadataText(e.target.value)}
                      spellCheck={false}
                      className="mono-area"
                    />
                    <span className="state-hint">{t("evaluation.experiment.variants.metadataHint")}</span>
                  </label>
                </div>
                {variantInvalid && <p className="inline-error">{variantInvalid}</p>}
                <InlineError error={variantError} fallback={t("errors.requestFailed")} />
                <div className="form-actions">
                  <button
                    type="submit"
                    className="button button-primary"
                    disabled={addingVariant || !label.trim() || !agentVersionId || !pricingId}
                  >
                    {addingVariant ? t("evaluation.experiment.variants.adding") : t("evaluation.experiment.variants.addVariant")}
                  </button>
                </div>
              </form>
            )}

            {experiment.variants.length === 0 ? (
              <EmptyState title={t("evaluation.experiment.variants.empty")} />
            ) : (
              <div className="data-table">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">{t("evaluation.experiment.variants.columns.label")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.ordinal")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.agentVersion")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.specHash")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.pricing")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.knowledgeSnapshots")}</th>
                      <th scope="col">{t("evaluation.experiment.variants.columns.variantHash")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {experiment.variants
                      .slice()
                      .sort((a, b) => a.ordinal - b.ordinal)
                      .map((variant) => (
                        <tr key={variant.id}>
                          <td data-label={t("evaluation.experiment.variants.columns.label")}>{variant.label}</td>
                          <td data-label={t("evaluation.experiment.variants.columns.ordinal")}>{variant.ordinal}</td>
                          <td data-label={t("evaluation.experiment.variants.columns.agentVersion")}>
                            <code>{variant.agent_version_id.slice(0, 8)}…</code>
                          </td>
                          <td data-label={t("evaluation.experiment.variants.columns.specHash")}>
                            <HashValue value={variant.resolved_spec_hash} label={t("evaluation.experiment.variants.columns.specHash")} />
                          </td>
                          <td data-label={t("evaluation.experiment.variants.columns.pricing")}>
                            {pricingName(variant.pricing_snapshot_id) ?? (
                              <code>{variant.pricing_snapshot_id.slice(0, 8)}…</code>
                            )}{" "}
                            <HashValue value={variant.pricing_snapshot_hash} label={t("evaluation.experiment.variants.columns.pricingHash")} />
                          </td>
                          <td data-label={t("evaluation.experiment.variants.columns.knowledgeSnapshots")}>
                            {formatNumber(variant.effective_knowledge_snapshots?.length ?? 0)}
                          </td>
                          <td data-label={t("evaluation.experiment.variants.columns.variantHash")}>
                            <HashValue value={variant.variant_hash} label={t("evaluation.experiment.variants.columns.variantHash")} />
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
            )}
            {experiment.spec_json && <TechnicalDetails value={experiment.spec_json} summary={t("common.technicalDetails")} />}
          </Panel>
        </>
      )}
    </div>
  );
}
