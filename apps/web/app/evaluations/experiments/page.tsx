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
import { takeEvaluationHandoff } from "@/lib/evaluation-intent-handoff";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import {
  EvaluationExperiment,
  type EvaluationProfilePreview,
  type ExperimentJudge,
  type JudgeRubric,
  createExperiment,
  getDataset,
  listDatasets,
  listDatasetVersions,
  listEvaluationProfiles,
  listExecutionPolicyVersions,
  listExperiments,
  listPricingSnapshots,
  previewEvaluationProfile,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import ProfilePreflight from "./profile-preflight";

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

function publishedIn(workspaceId: string) {
  return (row: { id: string; status?: string; workspace_id?: string }) =>
    row.status === "PUBLISHED" && typeof row.id === "string" && !!row.id.trim() &&
    (row.workspace_id === undefined || row.workspace_id === workspaceId);
}

async function loadDatasetOptions(auth: AuthInput, handoffId: string | null) {
  const page = await listDatasets(auth, { limit: 200 });
  const options = page.items.filter(item => item.workspace_id === auth.workspaceId ||
    (handoffId === null && item.workspace_id === undefined));
  if (handoffId && !page.items.some(item => item.id === handoffId) &&
      (page.total > page.items.length || page.items.length === 200)) {
    // The overview may have selected a later page. Read only the dataset metadata.
    try {
      const match = await getDataset(auth, handoffId);
      if (match.id === handoffId && match.workspace_id === auth.workspaceId) options.push(match);
    } catch (error) {
      if (!(error instanceof ApiError && (error.status === 403 || error.status === 404))) throw error;
    }
  }
  return options;
}

function useProfilePreview(
  { workspaceId, accessToken }: AuthInput,
  scope: string,
  versionId: string,
  split: string,
  profileId: string,
  checkTurns: boolean,
) {
  const [attempt, setAttempt] = useState(0);
  const key = versionId ? JSON.stringify([scope, versionId, split, profileId, checkTurns, attempt]) : "";
  const [result, setResult] = useState<{ key: string; preview: EvaluationProfilePreview | null } | null>(null);

  useEffect(() => {
    setResult(null);
    if (!key) return;
    const controller = new AbortController();
    const { signal } = controller;
    async function check() {
      try {
        const preview = await previewEvaluationProfile({ workspaceId, accessToken }, {
          dataset_version_id: versionId,
          split,
          profile_version_id: profileId || null,
          ...(checkTurns ? { interactive_version: "interactive-v2.2" } : {}),
        }, signal);
        if (signal.aborted) return;
        if (preview.split !== split || preview.mode !== (profileId ? "profile" : "native") ||
            typeof preview.compatible !== "boolean" ||
            ![preview.reasons, preview.categories, preview.recommended].every(
              list => Array.isArray(list) && list.every(item => typeof item === "string"),
            )) {
          setResult({ key, preview: null });
          return;
        }
        setResult({ key, preview });
      } catch {
        if (!signal.aborted) setResult({ key, preview: null });
      }
    }
    void check();
    return () => controller.abort();
  }, [key, workspaceId, accessToken, versionId, split, profileId, checkTurns]);

  // Gate synchronously, including the render before the previous effect is cleaned up.
  const current = result?.key === key ? result.preview : undefined;
  return {
    preview: current ?? undefined,
    failed: current === null,
    onRetry: () => setAttempt(n => n + 1),
  };
}

export default function EvaluationExperimentsPage() {
  const { t, locale, purposeLabel, formatDateTime } = useI18n();
  const zh = locale === "zh-CN";
  const ui = zh
    ? {
        executionPolicy: "执行策略",
        defaultPolicy: "系统只读（默认）",
        scoringProfile: "评分配置",
        noProfile: "原生评分（默认）",
        policyError: "执行策略加载失败",
        profileError: "评分配置加载失败",
        draft: "已带入开发实验草稿。请核对选项，预检通过后再创建。",
        missingDataset: "所选数据集已不可用，请重新选择数据集和版本。",
        reselect: "请重新选择",
        unavailable: "此前选择的版本已不可用，请重新选择。",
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
        noProfile: "Native scoring (default)",
        policyError: "Could not load execution policies",
        profileError: "Could not load scoring profiles",
        draft: "Development draft loaded. Review the options and create it after the scoring check passes.",
        missingDataset: "The selected dataset is unavailable. Choose a dataset and version again.",
        reselect: "Choose again",
        unavailable: "The previous version is unavailable. Choose another option.",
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
  const { workspaceId, accessToken, connected, sessionId, userId, permissions: granted, permissionsFailed } =
    useFrontendSession();
  const permissions = permissionsFailed ? null : granted;
  const canManage = permissions?.includes("evaluation_manage") === true;
  const canPlan = canManage && permissions?.includes("workspace_read") === true && permissions.includes("agent_run");
  const [experiments, setExperiments] = useState<EvaluationExperiment[]>([]);
  const [experimentTotal, setExperimentTotal] = useState<number | null>(null);
  const [extraPages, setExtraPages] = useState<EvaluationExperiment[][]>([]);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const formKey = JSON.stringify([sessionId, workspaceId, userId, connected, canManage]);
  const accessKey = JSON.stringify([formKey, permissions?.slice().sort()]);
  const [selectionScope, setSelectionScope] = useState(accessKey);
  const currentAccess = selectionScope === accessKey;
  const [openFormKey, setOpenFormKey] = useState<string | null>(null);
  const [handoffDatasetId, setHandoffDatasetId] = useState<string | null>(null);
  const fromOverview = handoffDatasetId !== null;
  const showForm = connected && canManage && openFormKey === formKey && (!fromOverview || (canPlan && currentAccess));
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [datasetId, setDatasetId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [selectedPurpose, setPurpose] = useState<(typeof PURPOSES)[number]>("DEVELOPMENT");
  const purpose = fromOverview ? "DEVELOPMENT" : selectedPurpose;
  const [repetitions, setRepetitions] = useState("1");
  const [policyVersionId, setPolicyVersionId] = useState("");
  const [profileVersionId, setProfileVersionId] = useState("");
  const [checkTurns, setCheckTurns] = useState(false);
  const datasetQuery = useWorkspaceData(
    auth => loadDatasetOptions(auth, handoffDatasetId),
    showForm ? JSON.stringify(["datasets", formKey, handoffDatasetId]) : "",
  );
  const datasets = datasetQuery.data ?? [];
  const validDataset = !!datasetId && datasetQuery.loaded && !datasetQuery.loading &&
    datasets.some(item => item.id === datasetId);
  const versionQuery = useWorkspaceData(
    auth => listDatasetVersions(auth, datasetId),
    showForm && validDataset ? JSON.stringify(["versions", formKey, datasetId]) : "",
  );
  const versions = (versionQuery.data ?? []).filter(publishedIn(workspaceId))
    .filter(item => fromOverview
      ? item.workspace_id === workspaceId && item.dataset_id === datasetId
      : item.dataset_id === undefined || item.dataset_id === datasetId);
  const policies = useWorkspaceData(listExecutionPolicyVersions, showForm ? `policy:${accessKey}` : "");
  const profiles = useWorkspaceData(listEvaluationProfiles, showForm ? `profile:${accessKey}` : "");
  const policyOptions = currentAccess ? policies.data?.filter(publishedIn(workspaceId)) ?? [] : [];
  const profileOptions = currentAccess ? profiles.data?.filter(publishedIn(workspaceId)) ?? [] : [];
  const validPolicy = !policyVersionId || (policies.loaded && !policies.loading &&
    policyOptions.some(item => item.id === policyVersionId));
  const validProfile = !profileVersionId || (profiles.loaded && !profiles.loading &&
    profileOptions.some(item => item.id === profileVersionId));
  const [holdoutBudget, setHoldoutBudget] = useState("");
  const split = splitForPurpose(purpose);
  const publishedVersion = showForm && validDataset && versionQuery.loaded && !versionQuery.loading &&
    versions.some(item => item.id === versionId);
  const preflight = useProfilePreview(
    { workspaceId, accessToken }, accessKey, publishedVersion && validProfile ? versionId : "",
    split, currentAccess ? profileVersionId : "", currentAccess && checkTurns,
  );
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
  const canSubmit = currentAccess && !creating && !!name.trim() && publishedVersion && validPolicy &&
    validProfile && judgeReady && preflight.preview?.compatible === true &&
    (split !== "HOLDOUT" || validHoldoutBudget);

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

  const activeScope = useRef(formKey);
  activeScope.current = formKey;
  const listGenerationRef = useRef(0);
  const createGenerationRef = useRef(0);

  useEffect(() => {
    if (showForm && canChooseJudge && currentAccess) return;
    setRubric("");
    setJudgeId("");
    setPriceId("");
  }, [showForm, canChooseJudge, currentAccess]);

  const clearDraft = useCallback(() => {
    createGenerationRef.current += 1;
    setCreating(false);
    setOpenFormKey(null);
    setHandoffDatasetId(null);
    setName("");
    setDescription("");
    setDatasetId("");
    setVersionId("");
    setPurpose("DEVELOPMENT");
    setRepetitions("1");
    setProfileVersionId("");
    setPolicyVersionId("");
    setCheckTurns(false);
    setHoldoutBudget("");
    setCreateError(null);
  }, []);

  function closeForm() {
    if (fromOverview) clearDraft();
    else setOpenFormKey(null);
  }

  useEffect(() => {
    if (currentAccess) return;
    setSelectionScope(accessKey);
    if (fromOverview || openFormKey !== formKey) {
      clearDraft();
      return;
    }
    setProfileVersionId("");
    setPolicyVersionId("");
    setCheckTurns(false);
    setHoldoutBudget("");
    setCreateError(null);
  }, [accessKey, currentAccess, fromOverview, openFormKey, formKey, clearDraft]);

  const awaitingPermissions = connected && permissions === null && !permissionsFailed;
  useEffect(() => {
    // Consume after commit. A second StrictMode setup finds no draft and leaves the form intact.
    if (typeof window === "undefined") return;
    const draft = takeEvaluationHandoff({ workspaceId, userId, sessionId: String(sessionId) }, awaitingPermissions);
    if (!draft || !connected || !canPlan) return;
    setHandoffDatasetId(draft.datasetId);
    setDatasetId(draft.datasetId);
    setVersionId(draft.versionId);
    setProfileVersionId(draft.profileVersionId);
    setName(draft.name);
    setCheckTurns(draft.checkTurns);
    setOpenFormKey(formKey);
  }, [formKey, workspaceId, userId, sessionId, connected, canPlan, awaitingPermissions]);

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
    setCreatedNotice(false);
    return () => {
      listGenerationRef.current += 1;
      createGenerationRef.current += 1;
    };
  }, [formKey]);

  const input = { workspaceId, accessToken };

  const loadMore = useCallback(async () => {
    if (!connected || loading || loadingMore) return;
    const generation = ++listGenerationRef.current;
    setLoadingMore(true);
    try {
      const offset = experiments.length + extraPages.flat().length;
      const page = await listExperiments(input, { limit: 50, offset });
      if (activeScope.current !== formKey || listGenerationRef.current !== generation) return;
      setExtraPages((current) => [...current, page.items]);
      setExperimentTotal(page.total);
      setHasMore(page.items.length === 50 && offset + page.items.length < page.total);
    } catch (caught) {
      if (activeScope.current === formKey && listGenerationRef.current === generation) setError(toApiError(caught, ""));
    } finally {
      if (activeScope.current === formKey && listGenerationRef.current === generation) setLoadingMore(false);
    }
  }, [connected, experiments.length, extraPages, loading, loadingMore, workspaceId, accessToken, formKey]);

  const refresh = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const generation = ++listGenerationRef.current;
    setLoadingMore(false);
    setLoading(true);
    try {
      const page = await listExperiments(input, { limit: 50 });
      if (activeScope.current !== formKey || listGenerationRef.current !== generation) return;
      setExperiments(page.items);
      setExperimentTotal(page.total);
      setExtraPages([]);
      setHasMore(page.items.length < page.total);
      setLoaded(true);
    } catch (caught) {
      if (activeScope.current === formKey && listGenerationRef.current === generation) setError(toApiError(caught, ""));
    } finally {
      if (activeScope.current === formKey && listGenerationRef.current === generation) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, formKey]);

  useEffect(() => {
    if (connected && !loaded) void refresh();
  }, [connected, loaded, refresh]);

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canManage) return;
    if (!canSubmit || activeScope.current !== formKey) return;
    const generation = ++createGenerationRef.current;
    const current = () => activeScope.current === formKey && createGenerationRef.current === generation;
    setCreateError(null);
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
      if (!current()) return;
      setName("");
      setDescription("");
      setOpenFormKey(null);
      setCreatedNotice(true);
      await refresh();
      if (!current()) return;
      if (fromOverview) clearDraft();
      // Client-side navigation keeps the session (and its in-memory access
      // token) alive; a full page load would discard both.
      router.push(`/evaluations/experiments/${encodeURIComponent(experiment.id)}`);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (current()) setCreateError(apiError);
    } finally {
      if (current()) setCreating(false);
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
              disabled={fromOverview && creating}
              onClick={() => showForm ? closeForm() : setOpenFormKey(formKey)}
            >
              {showForm ? ui.cancel : t("evaluation.experiments.create")}
            </button>
          ) : undefined
        }
      />

      <Panel ariaLabel={t("evaluation.experiments.title")}>
        {createdNotice && <p className="inline-notice">{t("evaluation.experiments.createdNotice")}</p>}

        {canManage && showForm && (
          <form className="eval-form" onSubmit={submitCreate} autoComplete={fromOverview ? "off" : undefined} noValidate>
            {fromOverview && <p className="inline-notice" role="status">{ui.draft}</p>}
            {datasetQuery.error && (
              <ErrorState
                code={datasetQuery.error.code}
                message={t("errors.loadEvaluation")}
                onRetry={datasetQuery.reload}
              />
            )}
            {datasetQuery.loading && <LoadingState label={t("common.loading")} />}
            <div className="form-grid">
              <label>
                {t("evaluation.experiments.labels.name")}
                <input required value={name} onChange={(e) => setName(e.target.value)} spellCheck={false} />
              </label>
              <label>
                {t("evaluation.experiments.datasetSelector.dataset")}
                <Select
                  value={datasetId}
                  disabled={!datasetQuery.loaded || datasetQuery.loading}
                  placeholder={datasetId && !datasetQuery.error ? (datasetQuery.loaded ? ui.reselect : t("common.loading")) : undefined}
                  onChange={id => {
                    if (id === datasetId) return;
                    setVersionId("");
                    setDatasetId(id);
                  }}
                  options={[{ value: "", label: "—" }, ...datasets.map((dataset) => ({ value: dataset.id, label: dataset.name }))]}
                />
                {datasetId && datasetQuery.loaded && !validDataset &&
                  <span className="inline-error" role="alert">{ui.missingDataset}</span>}
              </label>
              <label>
                {t("evaluation.experiments.datasetSelector.version")}
                {versionQuery.error ? (
                  <ErrorState
                    code={versionQuery.error.code}
                    message={t("errors.loadEvaluation")}
                    onRetry={versionQuery.reload}
                  />
                ) : validDataset && !versionQuery.loaded ? (
                  <span className="state-hint">{t("evaluation.experiments.datasetSelector.loadingVersions")}</span>
                ) : (
                  <Select
                    value={versionId}
                    onChange={setVersionId}
                    placeholder={versionId && versionQuery.loaded ? ui.reselect : undefined}
                    disabled={!validDataset || !versions.length}
                    options={[
                      { value: "", label: validDataset && !versions.length ? t("evaluation.experiments.datasetSelector.noPublished") : "—" },
                      ...versions.map((version) => ({
                        value: version.id,
                        label: `v${version.version_number} · ${version.item_count ?? "?"} ${ui.itemsUnit}`,
                      })),
                    ]}
                  />
                )}
                {versionId && versionQuery.loaded && !publishedVersion &&
                  <span className="inline-error" role="alert">{ui.unavailable}</span>}
                {validDataset && versionQuery.loaded && versions.length === 0 && !fromOverview && (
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
                  disabled={fromOverview}
                  onChange={(next) => setPurpose(next as (typeof PURPOSES)[number])}
                  options={(fromOverview ? ["DEVELOPMENT"] : PURPOSES).map((value) => ({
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
                  ariaLabel={ui.executionPolicy}
                  value={policyVersionId}
                  onChange={setPolicyVersionId}
                  disabled={creating || policies.loading}
                  options={[
                    { value: "", label: ui.defaultPolicy },
                    ...policyOptions.map((item) => ({
                      value: item.id,
                      label: `${item.mode ?? ui.executionPolicy} · v${item.revision ?? 1} · ${item.id.slice(0, 8)}`,
                    })),
                  ]}
                />
                {policies.loading && <span className="state-hint">{t("common.loading")}</span>}
                {policies.loaded && !policies.loading && !validPolicy &&
                  <span className="inline-error" role="alert">{ui.unavailable}</span>}
              </label>
              <label>
                {ui.scoringProfile}
                <Select
                  ariaLabel={ui.scoringProfile}
                  value={profileVersionId}
                  placeholder={profileVersionId ? (profiles.loading ? t("common.loading") : ui.reselect) : undefined}
                  onChange={setProfileVersionId}
                  disabled={creating || profiles.loading}
                  options={[
                    { value: "", label: ui.noProfile },
                    ...profileOptions.map((item) => ({
                      value: item.id,
                      label: `${item.name || ui.scoringProfile} · v${item.revision ?? 1} · ${item.id.slice(0, 8)}`,
                    })),
                  ]}
                />
                {profiles.loading && <span className="state-hint">{t("common.loading")}</span>}
                {profiles.loaded && !profiles.loading && !validProfile &&
                  <span className="inline-error" role="alert">{ui.unavailable}</span>}
              </label>
              {policies.error && (
                <ErrorState code={policies.error.code} message={ui.policyError} hint={ui.executionPolicy} onRetry={policies.reload} />
              )}
              {profiles.error && (
                <ErrorState code={profiles.error.code} message={ui.profileError} hint={ui.scoringProfile} onRetry={profiles.reload} />
              )}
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
            {publishedVersion && validProfile && (
              <ProfilePreflight {...preflight} split={split} zh={zh} />
            )}
            <InlineError error={createError} fallback={t("errors.requestFailed")} />
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={!canSubmit}
              >
                {creating ? t("evaluation.experiments.creating") : t("evaluation.experiments.create")}
              </button>
              <button type="button" className="button button-ghost" disabled={fromOverview && creating} onClick={closeForm}>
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
