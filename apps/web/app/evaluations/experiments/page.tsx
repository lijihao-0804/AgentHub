"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  EvaluationDataset,
  EvaluationDatasetVersion,
  EvaluationExperiment,
  ExecutionPolicyVersionOption,
  EvaluationProfileVersionOption,
  createExperiment,
  listDatasets,
  listDatasetVersions,
  listEvaluationProfiles,
  listExecutionPolicyVersions,
  listExperiments,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

const PURPOSES = ["DEVELOPMENT", "HOLDOUT_VALIDATION", "RELEASE_GATE"] as const;

/** Backend contract coupling; the backend remains the final authority. */
function splitForPurpose(purpose: string): string {
  return purpose === "DEVELOPMENT" ? "DEV" : "HOLDOUT";
}

export default function EvaluationExperimentsPage() {
  const { t, locale, purposeLabel, formatDateTime } = useI18n();
  const zh = locale === "zh-CN";
  const ui = zh
    ? {
        executionPolicy: "执行策略",
        defaultPolicy: "系统只读（默认）",
        scoringProfile: "评分档案",
        noProfile: "默认（无档案）",
        holdoutBudget: "Holdout 暴露上限",
        itemsUnit: "条",
        cancel: "取消",
      }
    : {
        executionPolicy: "Execution policy",
        defaultPolicy: "System read-only (default)",
        scoringProfile: "Scoring profile",
        noProfile: "Default (none)",
        holdoutBudget: "Holdout exposure limit",
        itemsUnit: "items",
        cancel: "Cancel",
      };
  const splitLabel = (split: string) =>
    split === "DEV"
      ? t("evaluation.experiments.splitLabels.DEV")
      : split === "HOLDOUT"
        ? t("evaluation.experiments.splitLabels.HOLDOUT")
        : split;
  const router = useRouter();
  const { workspaceId, accessToken, connected, sessionId, permissions } =
    useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const [experiments, setExperiments] = useState<EvaluationExperiment[]>([]);
  const [experimentTotal, setExperimentTotal] = useState<number | null>(null);
  const [extraPages, setExtraPages] = useState<EvaluationExperiment[][]>([]);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [datasets, setDatasets] = useState<EvaluationDataset[]>([]);
  const [datasetsLoaded, setDatasetsLoaded] = useState(false);
  const [datasetsLoading, setDatasetsLoading] = useState(false);
  const [datasetsError, setDatasetsError] = useState<ApiError | null>(null);
  const [datasetId, setDatasetId] = useState("");
  const [versions, setVersions] = useState<EvaluationDatasetVersion[]>([]);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [versionsError, setVersionsError] = useState<ApiError | null>(null);
  const [versionId, setVersionId] = useState("");
  const [purpose, setPurpose] = useState<(typeof PURPOSES)[number]>("DEVELOPMENT");
  const [repetitions, setRepetitions] = useState("1");
  const [policyVersionId, setPolicyVersionId] = useState("");
  const [profileVersionId, setProfileVersionId] = useState("");
  const [policyOptions, setPolicyOptions] = useState<ExecutionPolicyVersionOption[]>([]);
  const [profileOptions, setProfileOptions] = useState<EvaluationProfileVersionOption[]>([]);
  const [holdoutBudget, setHoldoutBudget] = useState("");
  const split = splitForPurpose(purpose);
  const maxHoldoutExposures = Number(holdoutBudget);
  const validHoldoutBudget = Number.isInteger(maxHoldoutExposures)
    && maxHoldoutExposures >= 1 && maxHoldoutExposures <= 2_147_483_647;
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<ApiError | null>(null);
  const [createdNotice, setCreatedNotice] = useState(false);
  const activeSessionRef = useRef(sessionId);
  const versionsRequestGenerationRef = useRef(0);
  activeSessionRef.current = sessionId;
  const listGenerationRef = useRef(0);

  useEffect(() => {
    listGenerationRef.current += 1;
    setLoadingMore(false);
    setExperiments([]);
    setExtraPages([]);
    setExperimentTotal(null);
    setHasMore(true);
    setError(null);
    setLoading(false);
    setLoaded(false);
    setShowForm(false);
    setName("");
    setDescription("");
    setDatasets([]);
    setDatasetsLoaded(false);
    setDatasetsLoading(false);
    setDatasetsError(null);
    setDatasetId("");
    setVersions([]);
    setVersionsLoading(false);
    setVersionsError(null);
    setVersionId("");
    setPurpose("DEVELOPMENT");
    setRepetitions("1");
    setCreating(false);
    setCreateError(null);
    setCreatedNotice(false);
  }, [sessionId]);

  const input = { workspaceId, accessToken };

  const loadMore = useCallback(async () => {
    if (!connected || loading || loadingMore) return;
    const requestSessionId = sessionId;
    const generation = ++listGenerationRef.current;
    setLoadingMore(true);
    try {
      const offset = experiments.length + extraPages.flat().length;
      const page = await listExperiments(input, { limit: 50, offset });
      if (activeSessionRef.current !== requestSessionId || listGenerationRef.current !== generation) return;
      setExtraPages((current) => [...current, page.items]);
      setExperimentTotal(page.total);
      setHasMore(page.items.length === 50 && offset + page.items.length < page.total);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId && listGenerationRef.current === generation) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId && listGenerationRef.current === generation) setLoadingMore(false);
    }
  }, [connected, experiments.length, extraPages, loading, loadingMore, workspaceId, accessToken, sessionId]);

  const refresh = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const requestSessionId = sessionId;
    const generation = ++listGenerationRef.current;
    setLoadingMore(false);
    setLoading(true);
    try {
      const page = await listExperiments(input, { limit: 50 });
      if (activeSessionRef.current !== requestSessionId || listGenerationRef.current !== generation) return;
      setExperiments(page.items);
      setExperimentTotal(page.total);
      setExtraPages([]);
      setHasMore(page.items.length < page.total);
      setLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId && listGenerationRef.current === generation) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId && listGenerationRef.current === generation) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  useEffect(() => {
    if (connected && !loaded) void refresh();
  }, [connected, loaded, refresh]);

  const loadDatasets = useCallback(async () => {
    if (!connected) return;
    const requestSessionId = sessionId;
    setDatasetsLoading(true);
    setDatasetsError(null);
    try {
      const page = await listDatasets(input, { limit: 200 });
      if (activeSessionRef.current !== requestSessionId) return;
      setDatasets(page.items);
      setDatasetsLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setDatasetsError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setDatasetsLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  useEffect(() => {
    if (connected && showForm && !datasetsLoaded) void loadDatasets();
  }, [connected, showForm, datasetsLoaded, loadDatasets]);

  const loadVersions = useCallback(async () => {
    const requestGeneration = versionsRequestGenerationRef.current + 1;
    versionsRequestGenerationRef.current = requestGeneration;
    if (!datasetId) {
      setVersions([]);
      setVersionId("");
      return;
    }
    const requestSessionId = sessionId;
    const isCurrentRequest = () =>
      activeSessionRef.current === requestSessionId && versionsRequestGenerationRef.current === requestGeneration;
    setVersionsLoading(true);
    setVersionsError(null);
    setVersionId("");
    try {
      const all = await listDatasetVersions(input, datasetId);
      if (!isCurrentRequest()) return;
      setVersions(all.filter((v) => v.status === "PUBLISHED"));
    } catch (caught) {
      if (isCurrentRequest()) setVersionsError(toApiError(caught, ""));
    } finally {
      if (isCurrentRequest()) setVersionsLoading(false);
    }
  }, [connected, workspaceId, accessToken, datasetId, sessionId]);

  useEffect(() => {
    void loadVersions();
  }, [loadVersions]);

  useEffect(() => {
    if (!showForm || !connected) return;
    let cancelled = false;
    void Promise.all([
      listExecutionPolicyVersions(input).catch(() => []),
      listEvaluationProfiles(input).catch(() => []),
    ]).then(([policies, profiles]) => {
      if (cancelled) return;
      setPolicyOptions(policies);
      setProfileOptions(profiles);
      if (!policyVersionId) {
        const published = policies.find((item) => item.status === "PUBLISHED") ?? policies[0];
        if (published) setPolicyVersionId(published.id);
      }
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showForm, connected, workspaceId, accessToken, sessionId]);

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canManage) return;
    setCreateError(null);
    if (!name.trim() || !versionId) return;
    if (split === "HOLDOUT" && !validHoldoutBudget) return;
    const requestSessionId = sessionId;
    setCreating(true);
    try {
      const experiment = await createExperiment(input, {
        name: name.trim(),
        description: description.trim() || null,
        dataset_version_id: versionId,
        split,
        purpose,
        repetitions: Number(repetitions) || 1,
        execution_policy_version_id: policyVersionId || null,
        profile_version_id: profileVersionId || null,
        budget_policy:
          split === "HOLDOUT" ? { holdout_max_exposures: maxHoldoutExposures } : null,
      });
      if (activeSessionRef.current !== requestSessionId) return;
      setName("");
      setDescription("");
      setShowForm(false);
      setCreatedNotice(true);
      await refresh();
      // Client-side navigation keeps the session (and its in-memory access
      // token) alive; a full page load would discard both.
      router.push(`/evaluations/experiments/${encodeURIComponent(experiment.id)}`);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setCreateError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setCreating(false);
    }
  }

  if (!connected) {
    return (
      <div className="page">
        <header className="page-header">
          <h1>{t("evaluation.experiments.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  const seenExperimentIds = new Set<string>();
  const visible: EvaluationExperiment[] = [];
  for (const experiment of [...experiments, ...extraPages.flat()]) {
    if (seenExperimentIds.has(experiment.id)) continue;
    seenExperimentIds.add(experiment.id);
    visible.push(experiment);
  }

  return (
    <div className="page">
      <CatalogPageHeader
        title={t("evaluation.experiments.title")}
        actions={
          canManage ? (
            <button
              type="button"
              className={showForm ? "button button-ghost" : "button button-primary"}
              onClick={() => setShowForm((v) => !v)}
            >
              {showForm ? ui.cancel : t("evaluation.experiments.create")}
            </button>
          ) : undefined
        }
      />

      <Panel ariaLabel={t("evaluation.experiments.title")}>
        {createdNotice && <p className="inline-notice">{t("evaluation.experiments.createdNotice")}</p>}

        {canManage && showForm && (
          <form className="eval-form" onSubmit={submitCreate} noValidate>
            {datasetsError && (
              <ErrorState
                code={datasetsError.code}
                message={datasetsError.message || t("errors.loadEvaluation")}
                onRetry={() => void loadDatasets()}
              />
            )}
            {datasetsLoading && !datasetsError && <LoadingState label={t("common.loading")} />}
            <div className="form-grid">
              <label>
                {t("evaluation.experiments.labels.name")}
                <input required value={name} onChange={(e) => setName(e.target.value)} spellCheck={false} />
              </label>
              <label>
                {t("evaluation.experiments.datasetSelector.dataset")}
                <Select
                  value={datasetId}
                  onChange={setDatasetId}
                  options={[{ value: "", label: "—" }, ...datasets.map((dataset) => ({ value: dataset.id, label: dataset.name }))]}
                />
              </label>
              <label>
                {t("evaluation.experiments.datasetSelector.version")}
                {versionsError ? (
                  <ErrorState
                    code={versionsError.code}
                    message={versionsError.message || t("errors.loadEvaluation")}
                    onRetry={() => void loadVersions()}
                  />
                ) : versionsLoading ? (
                  <span className="state-hint">{t("evaluation.experiments.datasetSelector.loadingVersions")}</span>
                ) : (
                  <Select
                    value={versionId}
                    onChange={setVersionId}
                    disabled={!datasetId}
                    options={[
                      { value: "", label: "—" },
                      ...(versions.length === 0 && datasetId && !versionsError
                        ? [{ value: "", label: t("evaluation.experiments.datasetSelector.noPublished") }]
                        : versions.map((version) => ({
                            value: version.id,
                            label: `v${version.version_number} · ${version.item_count ?? "?"} ${ui.itemsUnit}`,
                          }))),
                    ]}
                  />
                )}
                {datasetId && versions.length === 0 && !versionsError && !versionsLoading && (
                  <Link
                    className="button button-ghost button-sm"
                    href={`/evaluations/datasets/${encodeURIComponent(datasetId)}`}
                  >
                    {t("evaluation.experiments.datasetSelector.goPublish")}
                  </Link>
                )}
              </label>
              <label>
                {t("evaluation.experiments.labels.purpose")}
                <Select
                  value={purpose}
                  onChange={(next) => setPurpose(next as (typeof PURPOSES)[number])}
                  options={PURPOSES.map((value) => ({
                    value,
                    label: `${purposeLabel(value)} (${splitLabel(splitForPurpose(value))})`,
                  }))}
                />
              </label>
              <label>
                {t("evaluation.experiments.labels.repetitions")}
                <Select
                  value={repetitions}
                  onChange={setRepetitions}
                  options={[1, 2, 3, 4, 5].map((n) => ({ value: String(n), label: String(n) }))}
                />
              </label>
              <label>
                {ui.executionPolicy}
                <Select
                  value={policyVersionId}
                  onChange={setPolicyVersionId}
                  options={[
                    { value: "", label: ui.defaultPolicy },
                    ...policyOptions.map((item) => ({
                      value: item.id,
                      label: `${item.mode ?? "READ_ONLY"} · v${item.revision ?? 1}`,
                    })),
                  ]}
                />
              </label>
              <label>
                {ui.scoringProfile}
                <Select
                  value={profileVersionId}
                  onChange={setProfileVersionId}
                  options={[
                    { value: "", label: ui.noProfile },
                    ...profileOptions.map((item) => ({
                      value: item.id,
                      label: `${item.name ?? item.id.slice(0, 8)} · v${item.revision ?? 1}`,
                    })),
                  ]}
                />
              </label>
              {split === "HOLDOUT" ? (
                <label>
                  {ui.holdoutBudget}
                  <input
                    type="number"
                    min={1}
                    max={2_147_483_647}
                    step={1}
                    required
                    value={holdoutBudget}
                    onChange={(e) => setHoldoutBudget(e.target.value)}
                  />
                  <span className="state-hint">
                    {t("evaluation.experiment.facts.holdoutFreezeNotice")}
                  </span>
                </label>
              ) : null}
              <label>
                {t("evaluation.experiments.labels.description")}
                <textarea rows={2} value={description} onChange={(e) => setDescription(e.target.value)} />
              </label>
            </div>
            <InlineError error={createError} fallback={t("errors.requestFailed")} />
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={creating || !name.trim() || !versionId || (split === "HOLDOUT" && !validHoldoutBudget)}
              >
                {creating ? t("evaluation.experiments.creating") : t("evaluation.experiments.create")}
              </button>
              <button type="button" className="button button-ghost" onClick={() => setShowForm(false)}>
                {ui.cancel}
              </button>
            </div>
          </form>
        )}

        {error && (
          <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void refresh()} />
        )}
        {loading && experiments.length === 0 && !error && <LoadingState />}
        {loaded && experiments.length === 0 && !error && (
          <EmptyState title={t("evaluation.experiments.empty")} />
        )}

        {visible.length > 0 && (
          <div className="data-table">
            <table>
              <thead>
                <tr>
                  <th scope="col">{t("evaluation.experiments.columns.name")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.status")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.split")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.purpose")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.repetitions")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.build")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.holdoutExposure")}</th>
                  <th scope="col">{t("evaluation.experiments.columns.created")}</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((experiment) => (
                  <tr key={experiment.id}>
                    <td data-label={t("evaluation.experiments.columns.name")}>
                      <Link href={`/evaluations/experiments/${encodeURIComponent(experiment.id)}`}>{experiment.name}</Link>
                    </td>
                    <td data-label={t("evaluation.experiments.columns.status")}>
                      <StatusBadge status={experiment.status} />
                    </td>
                    <td data-label={t("evaluation.experiments.columns.split")}>{splitLabel(experiment.split)}</td>
                    <td data-label={t("evaluation.experiments.columns.purpose")}>
                      {purposeLabel(experiment.purpose)}
                    </td>
                    <td data-label={t("evaluation.experiments.columns.repetitions")}>{experiment.repetitions}</td>
                    <td data-label={t("evaluation.experiments.columns.build")}>
                      <code>{experiment.build_sha.slice(0, 7)}</code>
                    </td>
                    <td data-label={t("evaluation.experiments.columns.holdoutExposure")}>
                      {experiment.holdout_exposure_count ?? "—"}
                    </td>
                    <td data-label={t("evaluation.experiments.columns.created")}>{formatDateTime(experiment.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {visible.length > 0 && hasMore && (
          <div className="form-actions">
            <button
              type="button"
              className="button button-ghost"
              onClick={() => void loadMore()}
              disabled={loading || loadingMore}
            >
              {loadingMore ? t("common.loading") : t("evaluation.experiments.loadMore")}
            </button>
          </div>
        )}
      </Panel>
    </div>
  );
}
