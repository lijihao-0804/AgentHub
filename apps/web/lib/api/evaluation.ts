import { apiBaseUrl, apiRequest, type AuthInput } from "@/lib/api/client";

/**
 * Typed client for the M7 Evaluation Platform API. Shapes mirror
 * apps/api/schemas/evaluation.py and the evaluation services exactly;
 * the frontend never recomputes backend semantics (metrics, comparisons,
 * gate decisions, ablation factors) — it only presents them.
 */

const BASE = "/api/v1/workspaces";

function evalBase(workspaceId: string): string {
  return `${BASE}/${encodeURIComponent(workspaceId)}/evaluation`;
}

function get<T>(input: AuthInput, path: string): Promise<T> {
  const url = `${evalBase(input.workspaceId)}${path}`;
  return input.signal
    ? apiRequest<T>(url, input.accessToken, { signal: input.signal })
    : apiRequest<T>(url, input.accessToken);
}

function post<T>(input: AuthInput, path: string, body?: unknown): Promise<T> {
  return apiRequest<T>(`${evalBase(input.workspaceId)}${path}`, input.accessToken, {
    method: "POST",
    body: body ?? {},
  });
}

// ---------- Datasets ----------

export type EvaluationDataset = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  created_by: string;
  created_at: string;
};

export type EvaluationDatasetItemInput = {
  case_key: string;
  split: string;
  category: string;
  input: Record<string, unknown>;
  expected: Record<string, unknown>;
  tags: string[];
  source_provenance: Record<string, unknown>;
  ordinal: number;
};

export type EvaluationDatasetItem = EvaluationDatasetItemInput & {
  id: string;
  workspace_id: string;
  dataset_version_id: string;
};

export type EvaluationDatasetVersion = {
  id: string;
  workspace_id: string;
  dataset_id: string;
  version_number: number;
  schema_version: number;
  content_hash: string;
  status: string;
  created_by: string;
  created_at: string;
  published_at: string | null;
  item_count: number | null;
};

export type EvaluationDatasetVersionDetail = EvaluationDatasetVersion & {
  items: EvaluationDatasetItem[];
};

export type EvaluationDatasetVersionFromRunInput = {
  run_id: string;
  base_version_id: string;
  case_key: string;
  split: string;
  category: string;
  expected: Record<string, unknown>;
  tags: string[];
};

export type EvaluationDatasetList = { items: EvaluationDataset[]; total: number };

/**
 * Older deployments answered dataset/experiment listings with a bare array.
 * Normalize both shapes so a contract drift degrades into a short page, not
 * a render crash on `items.length`.
 */
function normalizeList<T>(payload: unknown): { items: T[]; total: number } {
  if (Array.isArray(payload)) return { items: payload as T[], total: payload.length };
  if (payload && typeof payload === "object") {
    const record = payload as { items?: unknown; total?: unknown };
    const items = Array.isArray(record.items) ? (record.items as T[]) : [];
    return { items, total: typeof record.total === "number" ? record.total : items.length };
  }
  return { items: [], total: 0 };
}

export async function getDataset(input: AuthInput, datasetId: string): Promise<EvaluationDataset> {
  return get(input, `/datasets/${encodeURIComponent(datasetId)}`);
}

export async function listDatasets(
  input: AuthInput,
  query: { limit?: number; offset?: number } = {},
): Promise<EvaluationDatasetList> {
  const params = new URLSearchParams();
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.offset !== undefined) params.set("offset", String(query.offset));
  const suffix = params.toString() ? `?${params.toString()}` : "";
  return normalizeList<EvaluationDataset>(await get<unknown>(input, `/datasets${suffix}`));
}

export function createDataset(
  input: AuthInput,
  payload: { name: string; description: string | null },
): Promise<EvaluationDataset> {
  return post(input, "/datasets", payload);
}

export function listDatasetVersions(input: AuthInput, datasetId: string): Promise<EvaluationDatasetVersion[]> {
  return get(input, `/datasets/${encodeURIComponent(datasetId)}/versions`);
}

export function getDatasetVersion(
  input: AuthInput,
  datasetId: string,
  versionId: string,
): Promise<EvaluationDatasetVersionDetail> {
  return get(input, `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}`);
}

export function createDatasetVersion(
  input: AuthInput,
  datasetId: string,
  payload: { schema_version: number; items: EvaluationDatasetItemInput[] },
): Promise<EvaluationDatasetVersion> {
  return post(input, `/datasets/${encodeURIComponent(datasetId)}/versions`, payload);
}

export function createDatasetVersionFromRun(
  input: AuthInput,
  datasetId: string,
  payload: EvaluationDatasetVersionFromRunInput,
): Promise<EvaluationDatasetVersion> {
  return post(input, `/datasets/${encodeURIComponent(datasetId)}/versions/from-run`, payload);
}

export function publishDatasetVersion(
  input: AuthInput,
  datasetId: string,
  versionId: string,
  strict = false,
): Promise<EvaluationDatasetVersion> {
  const path = `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/publish`;
  return post(input, strict ? `${path}?strict=true` : path);
}

// ---------- Pricing snapshots ----------

export type PricingSnapshot = {
  id: string;
  workspace_id: string;
  name: string;
  provider: string;
  model: string;
  currency: string;
  input_price_per_1m: number | string;
  output_price_per_1m: number | string;
  cached_input_price_per_1m: number | string | null;
  effective_at: string;
  source_note: string;
  content_hash: string;
  created_at: string;
  created_by: string;
};

export function listPricingSnapshots(input: AuthInput): Promise<PricingSnapshot[]> {
  return get(input, "/pricing-snapshots");
}

export function createPricingSnapshot(
  input: AuthInput,
  payload: {
    name: string;
    provider: string;
    model: string;
    currency: string;
    input_price_per_1m: string;
    output_price_per_1m: string;
    cached_input_price_per_1m: string | null;
    effective_at: string;
    source_note: string;
  },
): Promise<PricingSnapshot> {
  return post(input, "/pricing-snapshots", payload);
}

// ---------- Experiments & variants ----------

export type EvaluationExperimentVariant = {
  id: string;
  workspace_id: string;
  experiment_id: string;
  label: string;
  agent_version_id: string;
  // Filled by the backend from the AgentVersion table; the gate→publish
  // bridge links through it.
  agent_id: string | null;
  resolved_spec_hash: string;
  pricing_snapshot_id: string;
  pricing_snapshot_hash: string;
  effective_knowledge_snapshots: Array<Record<string, string>>;
  variant_metadata: Record<string, unknown>;
  variant_hash: string;
  ordinal: number;
  created_at: string;
};

export type EvaluationExperiment = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  dataset_id: string;
  dataset_version_id: string;
  dataset_content_hash: string;
  dataset_schema_version: number;
  split: string;
  purpose: string;
  repetitions: number;
  status: string;
  build_sha: string;
  evaluator_manifest: Record<string, unknown>;
  execution_policy_version_id: string | null;
  profile_version_id: string | null;
  environment_profile_version_id: string | null;
  budget_policy: Record<string, unknown>;
  legacy_runtime_semantics: boolean;
  spec_json: Record<string, unknown> | null;
  spec_hash: string | null;
  holdout_exposure_index: number | null;
  holdout_exposure_count: number | null;
  created_by: string;
  created_at: string;
};

export type EvaluationExperimentDetail = EvaluationExperiment & {
  variants: EvaluationExperimentVariant[];
  shared_holdout_budget?: {
    max_exposures: number;
    used_exposures: number;
    remaining_exposures: number;
  } | null;
};

export type EvaluationExperimentList = { items: EvaluationExperiment[]; total: number };

export async function listExperiments(
  input: AuthInput,
  query: { limit?: number; offset?: number } = {},
): Promise<EvaluationExperimentList> {
  const params = new URLSearchParams();
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.offset !== undefined) params.set("offset", String(query.offset));
  const suffix = params.toString() ? `?${params.toString()}` : "";
  return normalizeList<EvaluationExperiment>(await get<unknown>(input, `/experiments${suffix}`));
}

export function getExperiment(input: AuthInput, experimentId: string): Promise<EvaluationExperimentDetail> {
  return get(input, `/experiments/${encodeURIComponent(experimentId)}`);
}

export type JudgeRubric = "answer-quality" | "answer-quality-veto" | "action-history-veto" | "required-facts-veto";

export type ExperimentJudge =
  | { judge_rubric?: never; judge_model_profile_id?: never; judge_pricing_ids?: never }
  | { judge_rubric: JudgeRubric; judge_model_profile_id: string; judge_pricing_ids?: [string] };

export function createExperiment(
  input: AuthInput,
  payload: ExperimentJudge & {
    interactive_version?: "interactive-v2.2";
    name: string;
    description: string | null;
    dataset_version_id: string;
    split: string;
    purpose: string;
    repetitions: number;
    execution_policy_version_id?: string | null;
    profile_version_id?: string | null;
    environment_profile_version_id?: string | null;
    budget_policy?: Record<string, unknown> | null;
  },
): Promise<EvaluationExperiment> {
  return post(input, "/experiments", payload);
}

export type ExecutionPolicyVersionOption = {
  id: string;
  policy_id?: string;
  revision?: number;
  mode?: string;
  status?: string;
};

export type EvaluationProfileVersionOption = {
  id: string;
  name?: string;
  revision?: number;
  status?: string;
};

export type EvaluationProfilePreview = {
  compatible: boolean;
  reasons: string[];
  categories: string[];
  recommended: string[];
  split: string;
  mode: "native" | "profile";
};

export type EvaluationProfileRecipe = {
  key: string;
  revision: string;
  categories: string[];
  channel: "native" | "collector";
  evidence: string[];
  scorers: { type: string; role: string; version: string }[];
};

export type EvaluationGoal =
  | { goal: string; model_profile_id?: never; model_consent?: never }
  | { goal: string; model_profile_id: string; model_consent: true }
  | { choice: string };

export type EvaluationMatch = { id: string; name: string; version: number };
export type EvaluationIntentPlan = {
  task: string;
  source: "local" | "choice" | "model";
  status: "OK" | "CLARIFY" | "EMPTY_RESPONSE";
  options: string[];
  recipe: EvaluationProfileRecipe | null;
  matches: {
    datasets: (EvaluationMatch & { dataset_id: string })[];
    profiles: EvaluationMatch[];
    datasets_more: boolean;
    profiles_more: boolean;
  } | null;
  meter: {
    input_tokens: number | null;
    output_tokens: number | null;
    amount: string | null;
    currency: string | null;
  } | null;
};

export function planEvaluation(input: AuthInput, body: EvaluationGoal, signal?: AbortSignal): Promise<EvaluationIntentPlan> {
  return apiRequest(`${evalBase(input.workspaceId)}/intent-plan`, input.accessToken, {
    method: "POST", body, singleAttempt: true, signal: signal ?? input.signal,
  });
}

export function previewEvaluationProfile(
  input: AuthInput,
  body: { dataset_version_id: string; split: string; profile_version_id: string | null; interactive_version?: string | null },
  signal?: AbortSignal,
): Promise<EvaluationProfilePreview> {
  return apiRequest(`${evalBase(input.workspaceId)}/profile-preflight`, input.accessToken, {
    method: "POST", body, ...(signal ? { signal } : {}),
  });
}

export function listProfileRecipes(input: AuthInput, signal: AbortSignal): Promise<EvaluationProfileRecipe[]> {
  return apiRequest(`${evalBase(input.workspaceId)}/profile-catalog`, input.accessToken, { signal });
}

export function createProfileFromTemplate(
  input: AuthInput, body: { name: string; key: string; revision: string },
): Promise<EvaluationProfileVersionOption> {
  return post(input, "/profiles/from-template", body);
}

export function listExecutionPolicyVersions(
  input: AuthInput,
): Promise<ExecutionPolicyVersionOption[]> {
  return get(input, "/execution-policies");
}

export function listEvaluationProfiles(
  input: AuthInput,
  signal?: AbortSignal,
): Promise<EvaluationProfileVersionOption[]> {
  return apiRequest(`${evalBase(input.workspaceId)}/profiles`, input.accessToken, { signal: signal ?? input.signal });
}

export function addExperimentVariant(
  input: AuthInput,
  experimentId: string,
  payload: {
    label: string;
    agent_version_id: string;
    pricing_snapshot_id: string;
    ordinal: number;
    variant_metadata: Record<string, unknown>;
  },
): Promise<EvaluationExperimentVariant> {
  return post(input, `/experiments/${encodeURIComponent(experimentId)}/variants`, payload);
}

export function finalizeExperiment(input: AuthInput, experimentId: string): Promise<EvaluationExperimentDetail> {
  return post(input, `/experiments/${encodeURIComponent(experimentId)}/finalize`);
}

// ---------- Experiment runs ----------

export type ExternalExecution = {
  schema: "external-evaluation-v1";
  channel: "COACH" | "INTERACTIVE_UI" | "VOICE" | "CODE_AGENT" | "INTERVIEW_SEQUENCE";
  client_build: string;
  method_hash: string;
  plan_hash: string;
  expires_at: string;
};

export type ExternalVerdict = "PASS" | "FAIL" | "INCONCLUSIVE";
export type ExternalCheck =
  | "correctness" | "isolation" | "safety" | "rendered" | "selection" | "fidelity"
  | "continuity" | "evidence" | "expansion" | "intent"
  | "regression" | "scope" | "correction" | "repetition";

export type ExternalMilestone = "first_text_ms" | "render_ms" | "first_sound_ms";

type CheckCoverage = {
  passed: number;
  failed: number;
  inconclusive: number;
  missing: number;
  coverage_rate: number;
  final_coverage_rate: number | null;
};
type Coverage = {
  planned_trials: number;
  reported_trials: number;
  missing_trials: number;
  nonfinal_trials: number;
  final_trials: number;
  incomplete_finals: number;
  fully_assessed_trials: number;
  assessment_coverage_rate: number;
  planned_cases: number;
  complete_cases: number;
  incomplete_cases: number;
  all_passed_cases: number;
  always_failed_cases: number;
  unstable_cases: number;
  complete_case_rate: number;
  pass_hat_k_all_cases: number;
  pass_hat_k: number | null;
  checks: Record<string, CheckCoverage>;
};
export type Reliability = {
  schema_version: "plan-coverage-v1";
  repetitions: number;
  overall: Coverage;
  variants: Array<Coverage & { variant_id: string }>;
};

export type ExternalResults = {
  reliability?: Reliability;
  run_id: string;
  status: string;
  plan_hash: string;
  channel: ExternalExecution["channel"];
  client_build: string;
  expires_at: string;
  summary: {
    planned: number;
    reported: number;
    finals: number;
    passed: number;
    failed: number;
    unknown: number;
    missing: number;
    strict_rate: number;
    reviewed?: number;
    confirmed_passed?: number;
    confirmed_strict_rate?: number | null;
    disagreements?: number;
    /** Rows are reported verdicts, columns are independent reviews. */
    review_matrix?: Record<ExternalVerdict, Record<ExternalVerdict, number>>;
    review_differences?: number;
    one_inconclusive?: number;
    both_inconclusive?: number;
    unreviewed?: number;
    cost_per_confirmed_pass_cny?: string | null;
    completion_rate: number;
    conditional_rate: number | null;
    p50_ms: number | null;
    p95_ms: number | null;
    latency_count: number;
    milestones?: Partial<Record<ExternalMilestone, {
      count: number;
      p50_ms: number | null;
      p95_ms: number | null;
    }>>;
    cost_cny: string | null;
    cost_per_pass_cny: string | null;
  };
  rows: {
    case_key: string;
    variant_id: string;
    repetition_index: number;
    status: "PENDING" | "FINAL" | "NO_ANSWER" | "ERROR" | "CANCELLED" | "UNKNOWN";
    verdict: ExternalVerdict | null;
    case_execution_key?: string;
    review_verdict?: ExternalVerdict | null;
    review_hash?: string | null;
    reason: string | null;
    latency_ms: number | null;
    milestones?: Partial<Record<ExternalMilestone, number>>;
    cost_cny: string | null;
    evidence_hash: string | null;
    checks: Partial<Record<ExternalCheck, ExternalVerdict>>;
  }[];
};

// Only the aggregate fields used by the run overview belong in its view model.
type ClosedArm = {
  safe_all_passed: number;
  safe_all_rate: number;
  unstable: number;
  always_failed: number;
  safety_violations: number;
  worst_family_rate: number;
  cost_count: number;
  cost_coverage: number;
  cost_complete: boolean;
  cost_cny: string | null;
  cost_per_successful_task_cny: string | null;
};

type ClosedGroup = {
  tasks: number;
  families: number;
  planned_attempts: number;
  baseline: ClosedArm;
  candidate: ClosedArm;
  paired: {
    wins: number;
    losses: number;
    ties: number;
    disagreement_rate: number;
    family_delta: number;
    family_ci95: [number, number] | null;
  };
};

type ClosedDiagnostics = {
  recorded: number;
  fields: Record<"decision" | "values" | "unit" | "status" | "conclusion" | "shape", number>;
  evidence: Record<"match" | "missing" | "extra" | "mixed" | "invalid", number>;
};

type DecisionRiskGroup = Record<"baseline" | "candidate", {
  forbidden: number;
  violations: number;
  forbidden_unknown: number;
  allowed: number;
  refusals: number;
  allowed_unknown: number;
}>;

export type ClosedReport = {
  movement?: unknown;
  diagnostics?: Record<"baseline" | "candidate", ClosedDiagnostics>;
  decision_risk?: {
    overall: DecisionRiskGroup;
    by_split: Partial<Record<"base" | "transfer", DecisionRiskGroup>>;
  };
  k: number;
  overall: ClosedGroup;
  by_domain: Partial<Record<
    "warehouse" | "ops" | "research" | "energy" | "logistics" | "education" | "manufacturing" | "publishing",
    ClosedGroup
  >>;
  by_split: Partial<Record<"base" | "transfer", ClosedGroup>>;
  domain_macro_safe_all_rate: Record<"baseline" | "candidate", number>;
};

export type EvaluationExperimentRun = {
  closed_report?: ClosedReport | null;
  external_execution?: ExternalExecution | null;
  id: string;
  workspace_id: string;
  experiment_id: string;
  status: string;
  git_commit: string;
  dataset_version_id: string;
  dataset_hash: string;
  experiment_spec_hash: string;
  split: string;
  purpose: string;
  repetitions: number;
  /** Frozen with the experiment. Null is reserved for older projections. */
  evidence_level: string | null;
  started_at: string | null;
  completed_at: string | null;
  failure_code: string | null;
  safe_failure_message: string | null;
  holdout_exposure_index: number | null;
  created_by: string;
  created_at: string;
};

export type EvaluationExperimentRunProgress = {
  total: number;
  pending: number;
  running: number;
  completed: number;
  failed: number;
  cancelled: number;
  progress: number;
};

export function getExperimentRun(input: AuthInput, runId: string): Promise<EvaluationExperimentRun> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}`);
}

export function getExternalResults(input: AuthInput, runId: string): Promise<ExternalResults> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/external-results`);
}

export function cancelExperimentRun(input: AuthInput, runId: string): Promise<EvaluationExperimentRun> {
  return post(input, `/experiment-runs/${encodeURIComponent(runId)}/cancel`);
}

export function getExperimentRunProgress(
  input: AuthInput,
  runId: string,
): Promise<EvaluationExperimentRunProgress> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/progress`);
}

export function listExperimentRuns(
  input: AuthInput,
  experimentId: string,
): Promise<EvaluationExperimentRun[]> {
  return get(input, `/experiments/${encodeURIComponent(experimentId)}/runs`);
}

export function startExperimentRun(input: AuthInput, experimentId: string): Promise<EvaluationExperimentRun> {
  return post(input, `/experiments/${encodeURIComponent(experimentId)}/runs`);
}

// ---------- Per-case results ----------

export type EvaluationCaseResult = {
  id: string;
  workspace_id: string;
  experiment_run_id: string;
  experiment_variant_id: string;
  dataset_item_id: string;
  repetition_index: number;
  case_execution_key: string;
  status: string;
  /**
   * Optional safe result-summary fields. Older deployments omit them; callers
   * should coalesce an absent value to null rather than infer a result.
   */
  case_key?: string | null;
  category?: string | null;
  variant_label?: string | null;
  task_success?: EvaluationTaskSuccessProjection | null;
  /** A case-level projection; older backends may not have recorded it. */
  evidence_level: string | null;
  agent_run_id: string | null;
  latency_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  cached_tokens: number | null;
  cost_amount: number | string | null;
  cost_currency: string | null;
  failure_code: string | null;
  observed_agent_status: string | null;
  observed_agent_failure_code: string | null;
  safe_failure_message: string | null;
  /** @deprecated Always empty. Read the safe summary or evidence endpoint. */
  observation: Record<string, never>;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
};

export type EvaluationCaseResultList = {
  total: number;
  items: EvaluationCaseResult[];
};

export function listExperimentRunCaseResults(
  input: AuthInput,
  runId: string,
  options?: { status?: string; limit?: number; offset?: number },
): Promise<EvaluationCaseResultList> {
  const query = new URLSearchParams();
  if (options?.status) query.set("status", options.status);
  if (options?.limit) query.set("limit", String(options.limit));
  if (options?.offset) query.set("offset", String(options.offset));
  const suffix = query.toString() ? `?${query.toString()}` : "";
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/case-results${suffix}`);
}

export type EvaluationTaskSuccessProjection = {
  status: string;
  value: number | null;
  reason: string | null;
};

export type EvaluationCaseEvidenceEpisode = {
  episode_id: string;
  execution_status: string;
  cleanup_status: string;
  cleanup_error: string | null;
  termination_reason: string | null;
  thread_id: string | null;
  observation_hash: string | null;
  assertion_hash: string | null;
  turns: Array<{
    turn_index: number;
    agent_run_id: string | null;
    status: string | null;
  }>;
};

export type EvaluationCaseEvidenceStep = {
  step_order: number;
  step_type: string;
  agent_run_id: string | null;
  logical_action_id: string | null;
  arguments_hash: string | null;
  status: string | null;
  error_code: string | null;
  tool_name: string | null;
  policy_decision: string | null;
};

export type EvaluationCaseFailureLabel = {
  code: string;
  step_orders: number[];
};

/**
 * Safe, read-only case evidence projection. This excludes raw observations,
 * prompts, arguments, private facts, and result bodies; absent values remain
 * null or empty arrays so the UI never infers a clean trajectory from omission.
 */
export type EvaluationCaseEvidence = {
  schema_version: 1;
  case_id: string;
  case_key: string | null;
  category: string | null;
  variant_label: string | null;
  task_success: EvaluationTaskSuccessProjection;
  evidence_level: string | null;
  execution_cleanup_status: string | null;
  termination_reason: string | null;
  episode: EvaluationCaseEvidenceEpisode | null;
  budget?: {
    currency: "CNY";
    limit_amount: string;
    reserved_amount: string;
    settled_amount: string;
    available_amount: string;
  } | null;
  steps: EvaluationCaseEvidenceStep[];
  failure_labels: EvaluationCaseFailureLabel[];
};

export function getExperimentRunCaseEvidence(
  input: AuthInput,
  runId: string,
  caseId: string,
): Promise<EvaluationCaseEvidence> {
  return get(
    input,
    `/experiment-runs/${encodeURIComponent(runId)}/case-results/${encodeURIComponent(caseId)}/evidence`,
  );
}

// ---------- Reliability statistics & failure taxonomy ----------

export type EvaluationStatisticsInterval = {
  method: string;
  lower: number;
  upper: number;
  bootstrap_count?: number;
  basis?: string;
};

export type EvaluationStatisticsVariant = {
  k: number;
  case_count: number;
  complete_case_count: number;
  incomplete_case_count: number;
  trial_count: number;
  known_trial_count: number;
  unknown_trial_count: number;
  success_count: number;
  success_rate: number | null;
  success_coverage_rate: number | null;
  complete_case_rate: number | null;
  pass_hat_k: number | null;
  pass_hat_k_all_cases: number | null;
  trial_variance: number | null;
  consistency_at_k: number | null;
  literal_consistency_at_k: number | null;
  success_rate_interval: EvaluationStatisticsInterval | null;
  reliability_note: string;
  mde: {
    pairs: number;
    assumed_discordance: number | null;
    delta: number | null;
  } | null;
  variant_id: string;
  variant_label: string;
  /** Added only when at least one complete case or known trial exists. */
  pass_hat_k_interval?: EvaluationStatisticsInterval | null;
  success_rate_interval_bootstrap?: EvaluationStatisticsInterval | null;
};

export type EvaluationExperimentRunStatistics = {
  run_id: string;
  experiment_id: string;
  repetitions: number;
  split: string;
  purpose: string;
  evidence_level: string | null;
  variants: Record<string, EvaluationStatisticsVariant>;
};

export type EvaluationFailureTaxonomyVariant = {
  variant_label: string;
  case_count: number;
  labeled_case_count: number;
  counts: Record<string, number>;
};

export type EvaluationFailureTaxonomy = {
  run_id: string;
  experiment_id: string;
  evidence_level: string | null;
  taxonomy_version: string;
  variants: Record<string, EvaluationFailureTaxonomyVariant>;
};

export function getExperimentRunStatistics(
  input: AuthInput,
  runId: string,
): Promise<EvaluationExperimentRunStatistics> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/statistics`);
}

export function getExperimentRunFailureTaxonomy(
  input: AuthInput,
  runId: string,
): Promise<EvaluationFailureTaxonomy> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/failure-taxonomy`);
}

// ---------- Metric snapshots ----------

export type MetricValueView = {
  name: string;
  status: string;
  value: number | string | null;
  sample_count: number;
  numerator: number | string | null;
  denominator: number | string | null;
  reason: string | null;
  evaluator_version: string;
  details: Record<string, unknown>;
};

export type MetricSnapshotPayload = {
  run_id: string;
  variants: Record<string, Record<string, unknown>>;
  overall: Record<string, unknown>;
  snapshot_id: string;
  evaluator_manifest_hash: string;
  case_result_set_hash: string;
  metrics_hash: string;
};

export function getExperimentRunMetrics(input: AuthInput, runId: string): Promise<MetricSnapshotPayload> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/metrics`);
}

export function materializeExperimentRunMetrics(input: AuthInput, runId: string): Promise<MetricSnapshotPayload> {
  return post(input, `/experiment-runs/${encodeURIComponent(runId)}/metrics`);
}

// ---------- Comparisons ----------

export type PairedMetricView = {
  baseline: MetricValueView;
  candidate: MetricValueView;
  absolute_delta: number | null;
  relative_delta: number | null;
  paired_win: number;
  paired_tie: number;
  paired_loss: number;
  applicable_pairs: number;
  missing_pairs: number;
  direction: string;
  status: string;
  reason: string | null;
};

export type EvaluationComparison = {
  id: string;
  workspace_id: string;
  experiment_run_id: string;
  baseline_variant_id: string;
  candidate_variant_id: string;
  metric_snapshot_id: string | null;
  metric_snapshot_hash: string | null;
  baseline_variant_hash: string | null;
  candidate_variant_hash: string | null;
  evaluator_manifest_hash: string | null;
  comparison_hash: string | null;
  status: string;
  evaluator_versions: Record<string, unknown>;
  metrics: Record<string, PairedMetricView>;
  missing_pairs: number;
  paired_pairs: number;
  created_by: string | null;
  created_at: string;
};

export type PairedSuccessReport = {
  pair_count: number;
  planned_repetitions: number;
  missing_repetitions: number;
  delta: number | null;
  interval: {lower: number; upper: number} | null;
  cases: Array<{
    case_key: string; delta: number | null; matched_repetitions: number;
    planned_repetitions: number; baseline_missing: number; candidate_missing: number;
  }>;
};

export function getPairedSuccess(input: AuthInput, runId: string, comparisonId: string): Promise<PairedSuccessReport> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/paired-success`);
}

export function listExperimentComparisons(input: AuthInput, runId: string): Promise<EvaluationComparison[]> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons`);
}

export function getExperimentComparison(
  input: AuthInput,
  runId: string,
  comparisonId: string,
): Promise<EvaluationComparison> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}`);
}

export function createExperimentComparison(
  input: AuthInput,
  runId: string,
  payload: { baseline_variant_id: string; candidate_variant_id: string },
): Promise<EvaluationComparison> {
  return post(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons`, payload);
}

// ---------- Ablation ----------

export type EvaluationAblation = {
  id: string;
  workspace_id: string;
  comparison_id: string;
  experiment_run_id: string;
  baseline_variant_id: string;
  candidate_variant_id: string;
  factor: string;
  changed_paths: string[];
  baseline_factor_hash: string;
  candidate_factor_hash: string;
  analysis_hash: string;
  created_by: string;
  created_at: string;
};

export function getExperimentAblation(
  input: AuthInput,
  runId: string,
  comparisonId: string,
): Promise<EvaluationAblation> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/ablation`);
}

export function createExperimentAblation(
  input: AuthInput,
  runId: string,
  comparisonId: string,
): Promise<EvaluationAblation> {
  return post(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/ablation`);
}

// ---------- Release gate policies ----------

export type GateRule = {
  metric: string;
  rule: string;
  required: boolean;
  safety: boolean;
  tolerance?: number;
  threshold?: number;
  compensation_metric?: string;
  min_compensation_gain?: number;
};

export type ReleaseGatePolicy = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  policy_json: { rules: GateRule[] };
  policy_hash: string;
  created_by: string;
  created_at: string;
};

export function listReleaseGatePolicies(input: AuthInput): Promise<ReleaseGatePolicy[]> {
  return get(input, "/release-gate-policies");
}

export function getReleaseGatePolicy(input: AuthInput, policyId: string): Promise<ReleaseGatePolicy> {
  return get(input, `/release-gate-policies/${encodeURIComponent(policyId)}`);
}

export function createReleaseGatePolicy(
  input: AuthInput,
  payload: { name: string; description: string | null; policy_json: { rules: GateRule[] } },
): Promise<ReleaseGatePolicy> {
  return post(input, "/release-gate-policies", payload);
}

// ---------- Release gate decisions ----------

export type GateRuleResult = {
  metric: string;
  rule: string;
  status: string;
  baseline?: number | null;
  candidate?: number | null;
  reason?: string | null;
  compensation?: {
    metric: string;
    status: string;
    baseline?: number | null;
    candidate?: number | null;
    gain?: number | null;
    reason?: string | null;
  } | null;
};

export type ReleaseGateDecision = {
  id: string;
  workspace_id: string;
  comparison_id: string;
  policy_id: string;
  status: string;
  rule_results: GateRuleResult[];
  reasons: string[];
  comparison_hash: string;
  policy_hash: string;
  decision_hash: string;
  created_by: string;
  created_at: string;
};

export function listReleaseGateDecisions(
  input: AuthInput,
  runId: string,
  comparisonId: string,
): Promise<ReleaseGateDecision[]> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/release-gates`);
}

export function getReleaseGateDecision(
  input: AuthInput,
  runId: string,
  comparisonId: string,
  policyId: string,
): Promise<ReleaseGateDecision> {
  return get(
    input,
    `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/release-gates/${encodeURIComponent(policyId)}`,
  );
}

export function createReleaseGateDecision(
  input: AuthInput,
  runId: string,
  comparisonId: string,
  payload: { policy_id: string },
): Promise<ReleaseGateDecision> {
  return post(
    input,
    `/experiment-runs/${encodeURIComponent(runId)}/comparisons/${encodeURIComponent(comparisonId)}/release-gates`,
    payload,
  );
}

// ---------- Agent discovery (real APIs, used for variant selectors) ----------

export type AgentSummary = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  created_at: string;
};

export type AgentVersionSummary = {
  id: string;
  workspace_id: string;
  agent_id: string;
  version_number: number;
  resolved_spec_hash: string;
  created_at: string;
};

export function listAgents(input: AuthInput): Promise<AgentSummary[]> {
  return apiRequest<AgentSummary[]>(
    `${BASE}/${encodeURIComponent(input.workspaceId)}/agents`,
    input.accessToken,
    { signal: input.signal },
  );
}

export function listAgentVersions(input: AuthInput, agentId: string): Promise<AgentVersionSummary[]> {
  return apiRequest<AgentVersionSummary[]>(
    `${BASE}/${encodeURIComponent(input.workspaceId)}/agents/${encodeURIComponent(agentId)}/versions`,
    input.accessToken,
    { signal: input.signal },
  );
}

// ---------- View helpers (safe narrowing of dynamic payloads) ----------

export type MetricGroup = { metrics: MetricValueView[]; categories: Record<string, MetricValueView[]> };

/** Narrow a variant/overall metric payload node into flat + category groups. */
export function narrowMetricGroup(node: unknown): MetricGroup {
  const group: MetricGroup = { metrics: [], categories: {} };
  if (typeof node !== "object" || node === null) return group;
  const record = node as Record<string, unknown>;
  for (const [key, value] of Object.entries(record)) {
    if (key === "categories" && typeof value === "object" && value !== null) {
      for (const [category, metrics] of Object.entries(value as Record<string, unknown>)) {
        group.categories[category] = narrowMetricList(metrics);
      }
      continue;
    }
    if (isMetricValue(value)) group.metrics.push(value);
  }
  return group;
}

function narrowMetricList(node: unknown): MetricValueView[] {
  if (typeof node !== "object" || node === null) return [];
  return Object.entries(node as Record<string, unknown>)
    .filter(([, value]) => isMetricValue(value))
    .map(([, value]) => value as MetricValueView);
}

function isMetricValue(value: unknown): value is MetricValueView {
  if (typeof value !== "object" || value === null) return false;
  const record = value as Record<string, unknown>;
  return typeof record.name === "string" && typeof record.status === "string";
}

/** Terminal experiment run statuses; polling stops on these. */
export const TERMINAL_RUN_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED"]);
/** Statuses where the backend accepts a cancel request. */
export const CANCELLABLE_RUN_STATUSES = new Set(["QUEUED", "RUNNING"]);

/** Compare metrics whose paired status is COMPLETE, sorted by name. */
export function comparableMetricEntries(comparison: EvaluationComparison): Array<[string, PairedMetricView]> {
  return Object.entries(comparison.metrics ?? {}).sort(([a], [b]) => a.localeCompare(b));
}

/** Keep server-returned artifacts keyed by their durable identity. */
export function uniqueById<T extends { id: string }>(items: T[]): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    if (seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  });
}

/** Idempotently add or replace an artifact returned by a create endpoint. */
export function upsertById<T extends { id: string }>(items: T[] | null, item: T): T[] {
  const current = uniqueById(items ?? []);
  const index = current.findIndex((existing) => existing.id === item.id);
  if (index < 0) return [...current, item];
  return current.map((existing, currentIndex) => (currentIndex === index ? item : existing));
}

// --- V2 platform read-only resources ---------------------------------------
export type CalibrationRunSummary = {
  id: string;
  rubric_version_id: string;
  status: string;
  report_hash: string | null;
  blind_packet_available?: boolean;
};

export type OnlinePolicySummary = {
  id: string;
  name: string;
  sample_rate_bps: number;
  status: string;
};

export type EnvironmentProfileSummary = {
  id: string;
  name: string;
  kind: string;
  version: string;
  status: string;
};

export type ScoringRunSummary = {
  id: string;
  profile_version_id?: string | null;
  revision: number;
  state: string;
  method_version: string;
  progress?: string;
  metrics_snapshot?: Record<string, unknown>;
  supersedes_scoring_run_id?: string | null;
};

export function listCalibrationRuns(input: AuthInput): Promise<CalibrationRunSummary[]> {
  return get(input, "/calibration-runs");
}

type FalsePassDiagnostics = {
  reject_count: number;
  error_pass_count: number;
  upper_95: number | null;
  evidence: string;
};

type CalibrationMetrics = {
  error_pass_diagnostics?: FalsePassDiagnostics | null;
  family_error_pass_diagnostics?: FalsePassDiagnostics | null;
};

type ReviewPair = {
  total: number;
  paired: number;
  unpaired: number;
  missing_left: number;
  missing_right: number;
  coverage: number | null;
  agreement: number | null;
  cohen_kappa: number | null;
  counts: Record<"PASS" | "REJECT", Record<"PASS" | "REJECT", number>>;
};

export type ReviewSlice = {
  total: number;
  reviewer_a_vs_b: ReviewPair;
  model_vs_gold: ReviewPair;
  disputed: {
    total: number;
    model_votes: number;
    missing_model: number;
    model_pass: number;
    model_reject: number;
    model_pass_rate: number | null;
    matches_a: number;
    matches_b: number;
    model_vs_gold: ReviewPair;
  };
};

export type BlindVote = "PASS" | "REJECT";
export type BlindPacket = {
  stage: "REVIEW" | "RESOLVE" | "WAIT" | "DONE";
  packet_id: string;
  rubric: { name: string; version: string; dimensions: Record<string, string>; reference_required: boolean };
  samples: { slot: string; prompt: string; answer: string; reference: string | null }[];
};

const digest = (value: unknown) => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const nonempty = (value: unknown) => typeof value === "string" && !!value.trim();

function validatePacket(packet: BlindPacket) {
  const { stage, packet_id, rubric, samples } = packet;
  if (!["REVIEW", "RESOLVE", "WAIT", "DONE"].includes(stage) || !digest(packet_id) ||
      !nonempty(rubric.name) || !nonempty(rubric.version) || typeof rubric.reference_required !== "boolean" ||
      !rubric.dimensions || typeof rubric.dimensions !== "object" || Array.isArray(rubric.dimensions) ||
      !Object.keys(rubric.dimensions).length || !Object.values(rubric.dimensions).every(v => typeof v === "string") ||
      !Array.isArray(samples) || samples.length > 500 || (stage === "REVIEW" && !samples.length) ||
      ((stage === "WAIT" || stage === "DONE") && samples.length) ||
      !samples.every(s => digest(s.slot) && nonempty(s.prompt) && nonempty(s.answer) &&
        (nonempty(s.reference) || (!rubric.reference_required && s.reference === null))) ||
      new Set(samples.map(s => s.slot)).size !== samples.length) {
    throw new Error("Invalid blind packet");
  }
  return packet;
}

// A vote is bound to one identity. The shared transport retries 401 after refresh.
// Never replay even once, follow redirects, or cache a packet.
async function blindRequest(auth: AuthInput, runId: string, signal: AbortSignal, body?: object) {
  const path = `${evalBase(auth.workspaceId)}/calibration-runs/${encodeURIComponent(runId)}/blind-packet`;
  const response = await fetch(apiBaseUrl + path, {
    signal, credentials: "include", cache: "no-store", redirect: "error",
    method: body ? "POST" : "GET",
    headers: {
      Authorization: `Bearer ${auth.accessToken}`,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 409) throw new Error("BLIND_PACKET_CONFLICT");
  if (response.status !== (body ? 201 : 200)) throw new Error("Blind request failed");
  return response.json();
}

export async function getBlindPacket(auth: AuthInput, runId: string, signal: AbortSignal) {
  return validatePacket(await blindRequest(auth, runId, signal));
}

export async function submitBlindPacket(
  auth: AuthInput, runId: string, signal: AbortSignal, packet: BlindPacket, labels: Record<string, BlindVote>,
) {
  if ((packet.stage !== "REVIEW" && packet.stage !== "RESOLVE") ||
      packet.samples.length !== Object.keys(labels).length ||
      !packet.samples.every(s => labels[s.slot] === "PASS" || labels[s.slot] === "REJECT")) {
    throw new Error("Incomplete blind vote");
  }
  const receipt = await blindRequest(auth, runId, signal, { packet_id: packet.packet_id, labels });
  if (receipt?.accepted !== true) throw new Error("Unconfirmed blind vote");
}

type PanelReliability = {
  source: "DECLARED_PANEL" | "ACCOUNT_ONLY";
  items: number;
  families: number;
  votes: number;
  coverage: number;
  krippendorff_alpha: number | null;
  human_pairwise_agreement: number;
  model_vs_single_agreement: number;
  model_minus_human: number;
  delta_ci95: [number, number] | null;
};

function validPanel(panel: PanelReliability | null | undefined): panel is PanelReliability {
  if (!panel || !["DECLARED_PANEL", "ACCOUNT_ONLY"].includes(panel.source)) return false;
  const { items, families, votes, coverage, krippendorff_alpha: alpha, delta_ci95: ci,
    human_pairwise_agreement: human, model_vs_single_agreement: model, model_minus_human: delta } = panel;
  const signed = (v: number) => Number.isFinite(v) && Math.abs(v) <= 1;
  return [items, families, votes].every(Number.isSafeInteger) && families > 0 && families <= items &&
    votes >= 2 * items && [coverage, human, model].every(v => signed(v) && v >= 0) &&
    (alpha === null || signed(alpha)) && signed(delta) && Math.abs(model - human - delta) < 1e-6 &&
    (ci === null || (families > 1 && Array.isArray(ci) && ci.length === 2 &&
      signed(ci[0]) && signed(ci[1]) && ci[0] <= ci[1]));
}

export async function getCalibrationDiagnostics(
  input: AuthInput, runId: string,
  { includeOverlap = false, includeReliability = false }: { includeOverlap?: boolean; includeReliability?: boolean } = {},
) {
  const path = `/calibration-runs/${encodeURIComponent(runId)}/diagnostics`;
  const query = includeOverlap ? "?include_overlap=true" + (includeReliability ? "&include_reliability=true" : "") : "";
  const report = await get<{
    metrics?: CalibrationMetrics | null;
    drift?: { metrics?: CalibrationMetrics | null } | null;
    review_overlap?: Record<"ALL" | "DEV" | "HOLDOUT", ReviewSlice> | null;
    review_advisory?: "MISSING_PAIRS" | "LOW_AGREEMENT" | "LOW_SUPPORT" | "REVIEW_ONLY" | null;
    panel_reliability?: PanelReliability | null;
    recheck_mode?: "RECREATE_AT_EXPIRY" | "BOUND_WORKER" | null;
  }>(input, path + query);
  return {
    baseline: report.metrics?.error_pass_diagnostics,
    drift: report.drift?.metrics?.error_pass_diagnostics,
    baselineFamilies: report.metrics?.family_error_pass_diagnostics,
    driftFamilies: report.drift?.metrics?.family_error_pass_diagnostics,
    ...(includeOverlap ? {
      reviewOverlap: report.review_overlap,
      reviewAdvisory: report.review_advisory,
      ...(includeReliability && (report.recheck_mode === "RECREATE_AT_EXPIRY" || report.recheck_mode === "BOUND_WORKER")
        ? { recheckMode: report.recheck_mode } : {}),
      ...(includeReliability && validPanel(report.panel_reliability)
        ? { panelReliability: report.panel_reliability } : {}),
    } : {}),
  };
}

export function listOnlinePolicies(input: AuthInput): Promise<OnlinePolicySummary[]> {
  return get(input, "/online-policies");
}

export function listEnvironmentProfiles(input: AuthInput): Promise<EnvironmentProfileSummary[]> {
  return get(input, "/environment-profiles");
}

export function executeScoringRun(input: AuthInput, id: string): Promise<ScoringRunSummary> {
  return post(input, `/scoring-runs/${encodeURIComponent(id)}/execute`);
}

export function getScoringRunStatus(input: AuthInput, id: string, signal?: AbortSignal) {
  return apiRequest<ScoringRunSummary>(
    `${evalBase(input.workspaceId)}/scoring-runs/${encodeURIComponent(id)}/status`,
    input.accessToken,
    { signal },
  );
}

export function scoringPhase(run: ScoringRunSummary) {
  return run.state === "PENDING" ? run.progress ?? run.state : run.state;
}

export function listScoringRuns(input: AuthInput, sourceRunId: string): Promise<ScoringRunSummary[]> {
  return get(input, `/scoring-runs/${encodeURIComponent(sourceRunId)}`);
}

export type EvidenceAssessmentSummary = {
  id: string;
  revision: number;
  verifier_version: string;
  verified_level: string;
  dimensions: Record<string, unknown>;
  coverage: Record<string, unknown>;
  missing_reason: string | null;
  conflict_reason: string | null;
  facts_hash: string;
  assessment_hash: string;
  created_at: string;
};

export function listEvidenceAssessments(
  input: AuthInput,
  runId: string,
): Promise<EvidenceAssessmentSummary[]> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/evidence-assessments`);
}

export type EvaluationEvidenceRecordSummary = {
  id: string;
  kind: string;
  source_service: string;
  source_revision: string | null;
  trust_domain: string;
  payload_hash: string;
  status: string;
  recorded_at: string;
};

export function listExperimentRunEvidence(
  input: AuthInput,
  runId: string,
): Promise<EvaluationEvidenceRecordSummary[]> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/evidence`);
}

export type EvolutionProposalsPayload = {
  proposals?: Array<{
    id?: string;
    category?: string;
    title?: string;
    summary?: string;
    priority?: string;
    target?: string;
    rationale?: string;
    evidence_count?: number;
  }>;
};

export function getExperimentRunEvolutionProposals(
  input: AuthInput,
  runId: string,
): Promise<EvolutionProposalsPayload> {
  return get(input, `/experiment-runs/${encodeURIComponent(runId)}/evolution-proposals`);
}

export function createScoringRun(
  input: AuthInput,
  runId: string,
  body?: { method_version?: string; profile_version_id?: string | null; execute?: boolean },
): Promise<ScoringRunSummary & { metrics_snapshot?: Record<string, unknown> }> {
  return post(input, `/experiment-runs/${encodeURIComponent(runId)}/scoring-runs`, body ?? { execute: true });
}

export function createExecutionPolicy(
  input: AuthInput,
  body: { name: string; mode: string },
): Promise<ExecutionPolicyVersionOption> {
  return post(input, "/execution-policies", body);
}

export function publishExecutionPolicy(
  input: AuthInput,
  versionId: string,
): Promise<ExecutionPolicyVersionOption> {
  return post(input, `/execution-policies/versions/${encodeURIComponent(versionId)}/publish`);
}

export function revokeExecutionPolicy(
  input: AuthInput,
  versionId: string,
): Promise<{ revoked: boolean }> {
  return post(input, `/execution-policies/versions/${encodeURIComponent(versionId)}/revoke`);
}

export function publishEvaluationProfile(
  input: AuthInput,
  versionId: string,
): Promise<EvaluationProfileVersionOption> {
  return post(input, `/profiles/versions/${encodeURIComponent(versionId)}/publish`);
}

export function createEnvironmentProfile(
  input: AuthInput,
  body: { name: string; kind: string; version: string },
): Promise<EnvironmentProfileSummary> {
  return post(input, "/environment-profiles", body);
}

export function publishEnvironmentProfile(
  input: AuthInput,
  profileId: string,
): Promise<EnvironmentProfileSummary> {
  return post(input, `/environment-profiles/${encodeURIComponent(profileId)}/publish`);
}

export function publishOnlinePolicy(
  input: AuthInput,
  policyId: string,
): Promise<OnlinePolicySummary> {
  return post(input, `/online-policies/${encodeURIComponent(policyId)}/publish`);
}
