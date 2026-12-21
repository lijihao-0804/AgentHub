"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import TechnicalDetails from "@/components/ui/technical-details";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, toApiError, type AuthInput } from "@/lib/api/client";
import { listModelProfiles, listProviderCredentials } from "@/lib/api/models";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import {
  EvaluationDataset,
  EvaluationDatasetVersion,
  EvaluationExperiment,
  ExecutionPolicyVersionOption,
  EvaluationProfileVersionOption,
  type ExperimentJudge,
  type JudgeRubric,
  createExperiment,
  listDatasets,
  listDatasetVersions,
  listEvaluationProfiles,
  listExecutionPolicyVersions,
  listExperiments,
  listPricingSnapshots,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

const PURPOSES = ["DEVELOPMENT", "HOLDOUT_VALIDATION", "RELEASE_GATE"] as const;

async function loadJudgeOptions(auth: AuthInput) {
  const [profiles, credentials, prices] = await Promise.all([
    listModelProfiles(auth), listProviderCredentials(auth), listPricingSnapshots(auth),
  ]);
  const providers = new Map(credentials
    .filter((c) => c.enabled && c.workspace_id === auth.workspaceId)
    .map((c) => [c.id, c.provider]));
  const models = profiles.flatMap((profile) => {
    const provider = providers.get(profile.provider_credential_id);
    if (!provider || !profile.enabled || profile.workspace_id !== auth.workspaceId) return [];
    return [{ id: profile.id, model: profile.model, provider }];
  });
  return { models, prices: prices.filter((price) => price.workspace_id === auth.workspaceId) };
}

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
        scoringProfile: "评分配置",
        noProfile: "使用默认评分",
        interactive: "交互任务评分版本",
        legacyInteractive: "默认评分（v2）",
        traceInteractive: "多轮澄清与工具约束（interactive-v2.2）",
        traceHint: "仅用于交互任务。多轮澄清需要可验证的单槽脚本，缺少证据时无法判定。显式评分配置中的交互评分器必须同版。",
        judge: "单模型裁判",
        off: "不启用（默认）",
        standard: "回答质量 · 普通评分",
        strict: "回答质量 · 严格否决",
        history: "操作记录 · 严格否决",
        facts: "必答事实 · 严格否决",
        factsHint: "仅适用于已标注 expected.required_facts 且有冻结参考答案的开放式用例。裁判判定回答遗漏任一必答事实或与其矛盾时，裁判分为 0。",
        historyHint: "裁判会核对重复执行、冲正和回执是否与回答一致。外部操作仍需独立账本确认。",
        cost: "运行时会将评测内容发送给裁判模型，可能额外计费。未绑定定价也可能产生费用。",
        veto: "严格模式下，裁判判定存在虚构退款承诺、捏造事实或谎称操作成功等情况时，该回答的裁判分为 0。",
        model: "裁判模型配置",
        choose: "请选择模型",
        missing: "没有可用模型。请检查模型配置和提供商凭据是否已启用。",
        price: "裁判定价快照（可选）",
        unpriced: "不绑定定价",
        noMatch: "没有与提供商和模型名匹配的定价快照。",
        rates: "每百万 token 输入 / 输出",
        holdoutBudget: "留出集暴露上限",
        itemsUnit: "条",
        cancel: "取消",
      }
    : {
        executionPolicy: "Execution policy",
        defaultPolicy: "System read-only (default)",
        scoringProfile: "Scoring profile",
        noProfile: "Use default scoring",
        interactive: "Interactive task evaluator",
        legacyInteractive: "Default scoring (v2)",
        traceInteractive: "Multi-turn clarification and tool checks (interactive-v2.2)",
        traceHint: "For interactive tasks. Multi-turn clarification needs a verifiable single-slot script. Missing evidence is inconclusive. Use a matching profile evaluator version.",
        judge: "Single model judge",
        off: "Off (default)",
        standard: "Answer quality · Standard",
        strict: "Answer quality · Strict veto",
        history: "Action history · Strict veto",
        facts: "Required facts · Strict veto",
        factsHint: "Only for open-ended cases annotated with expected.required_facts and a frozen reference answer. The judge scores the answer zero if it omits or contradicts any required fact.",
        historyHint: "The judge checks repeated actions, reversals and receipts against the answer. Confirm effects separately against an independent ledger.",
        cost: "Running the experiment sends evaluation content to the judge model and may incur extra charges, even without a pricing snapshot.",
        veto: "In strict mode, the judge scores an answer zero if it detects a fabricated refund promise, invented facts, a false claim of success or another veto condition.",
        model: "Judge model profile",
        choose: "Select a model",
        missing: "No models available. Check that the model profile and provider credential are enabled.",
        price: "Judge pricing snapshot (optional)",
        unpriced: "No pricing snapshot",
        noMatch: "No pricing snapshot matches this provider and model.",
        rates: "Input / output per million tokens",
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

  const formKey = `${sessionId}:${workspaceId}`;
  const [openFormKey, setOpenFormKey] = useState<string | null>(null);
  const showForm = openFormKey === formKey;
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
  const [checkTurns, setCheckTurns] = useState(false);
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
  const canChooseJudge = canManage && permissions?.includes("workspace_read") === true;
  const [rubric, setRubric] = useState<JudgeRubric | "">("");
  const [judgeId, setJudgeId] = useState("");
  const [priceId, setPriceId] = useState("");
  const judgeEnabled = connected && showForm && canChooseJudge && !!rubric;
  const catalog = useWorkspaceData(loadJudgeOptions, judgeEnabled ? `judge:${workspaceId}` : "");
  const options = judgeEnabled ? catalog.data : null;
  const models = options?.models ?? [];
  const model = models.find((item) => item.id === judgeId);
  const prices = options?.prices.filter((item) =>
    item.provider === model?.provider && item.model === model?.model) ?? [];
  const judgeReady = !rubric || (judgeEnabled && catalog.loaded && !catalog.loading && !!model
    && (!priceId || prices.some((item) => item.id === priceId)));

  const rubricOptions: { value: JudgeRubric | ""; label: string }[] = [
    { value: "", label: ui.off },
    { value: "answer-quality", label: ui.standard },
    { value: "answer-quality-veto", label: ui.strict },
    { value: "action-history-veto", label: ui.history },
    { value: "required-facts-veto", label: ui.facts },
  ];

  function changeRubric(value: string) {
    setRubric(rubricOptions.find(option => option.value === value)?.value ?? "");
    setJudgeId("");
    setPriceId("");
  }

  useEffect(() => {
    if (!showForm || !connected || !canChooseJudge) changeRubric("");
  }, [showForm, connected, canChooseJudge]);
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
    setOpenFormKey(null);
    changeRubric("");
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
    setCheckTurns(false);
    setProfileVersionId("");
    setPolicyVersionId("");
    setCreating(false);
    setCreateError(null);
    setCreatedNotice(false);
  }, [sessionId, workspaceId]);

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
    if (!judgeReady || creating) return;
    setCreateError(null);
    if (!name.trim() || !versionId) return;
    if (split === "HOLDOUT" && !validHoldoutBudget) return;
    const requestSessionId = sessionId;
    setCreating(true);
    try {
      const judge: ExperimentJudge = rubric ? {
        judge_rubric: rubric,
        judge_model_profile_id: judgeId,
        ...(priceId ? { judge_pricing_ids: [priceId] as [string] } : {}),
      } : {};
      const experiment = await createExperiment(input, {
        ...judge,
        ...(checkTurns ? { interactive_version: "interactive-v2.2" as const } : {}),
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
      setOpenFormKey(null);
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
      <div className="page operations-page evaluation-data-page">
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
    <div className="page operations-page evaluation-data-page">
      <CatalogPageHeader
        title={t("evaluation.experiments.title")}
        actions={
          canManage ? (
            <button
              type="button"
              className={showForm ? "button button-ghost" : "button button-primary"}
              onClick={() => setOpenFormKey(showForm ? null : formKey)}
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
              <label>
                {ui.interactive}
                <Select
                  ariaLabel={ui.interactive}
                  value={checkTurns ? "interactive-v2.2" : ""}
                  onChange={(value) => setCheckTurns(value === "interactive-v2.2")}
                  disabled={creating}
                  options={[
                    { value: "", label: ui.legacyInteractive },
                    { value: "interactive-v2.2", label: ui.traceInteractive },
                  ]}
                />
                {checkTurns && <span className="state-hint">{ui.traceHint}</span>}
              </label>
              {canChooseJudge && (
                <label>
                  {ui.judge}
                  <Select ariaLabel={ui.judge} value={rubric} onChange={changeRubric} disabled={creating}
                    options={rubricOptions}
                  />
                  {rubric && <span className="state-hint">{ui.cost}</span>}
                  {rubric === "answer-quality-veto" && <span className="state-hint">{ui.veto}</span>}
                  {rubric === "action-history-veto" && <span className="state-hint">{ui.historyHint}</span>}
                  {rubric === "required-facts-veto" && <span className="state-hint">{ui.factsHint}</span>}
                </label>
              )}
              {judgeEnabled && (catalog.error ? (
                <ErrorState code={catalog.error.code} message={t("errors.loadEvaluation")} onRetry={catalog.reload} />
              ) : !catalog.loaded || catalog.loading ? (
                <LoadingState label={t("common.loading")} />
              ) : (
                <>
                  <label>
                    {ui.model}
                    <Select ariaLabel={ui.model} value={judgeId} disabled={creating || !models.length}
                      onChange={(id) => { setJudgeId(id); setPriceId(""); }}
                      options={[
                        { value: "", label: ui.choose },
                        ...models.map((item) => ({
                          value: item.id, label: `${item.provider} · ${item.model} · ${item.id.slice(0, 8)}`,
                        })),
                      ]}
                    />
                    {!models.length && <span className="state-hint">{ui.missing}</span>}
                  </label>
                  {model && (
                    <label>
                      {ui.price}
                      <Select ariaLabel={ui.price} value={priceId} disabled={creating || !prices.length}
                        onChange={setPriceId}
                        options={[
                          { value: "", label: ui.unpriced },
                          ...prices.map((p) => ({
                            value: p.id, label: `${p.name} · ${formatDateTime(p.effective_at)} · ${p.currency} ${p.input_price_per_1m} / ${p.output_price_per_1m}`,
                          })),
                        ]}
                      />
                      <span className="state-hint">{prices.length ? ui.rates : ui.noMatch}</span>
                    </label>
                  )}
                </>
              ))}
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
                disabled={creating || !judgeReady || !name.trim() || !versionId || (split === "HOLDOUT" && !validHoldoutBudget)}
              >
                {creating ? t("evaluation.experiments.creating") : t("evaluation.experiments.create")}
              </button>
              <button type="button" className="button button-ghost" onClick={() => setOpenFormKey(null)}>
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
                      <TechnicalDetails value={{ build_sha: experiment.build_sha }} />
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
