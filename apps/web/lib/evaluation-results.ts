import type {
  EvaluationCaseEvidenceStep,
  EvaluationCaseResult,
  PairedSuccessReport,
  EvaluationFailureTaxonomyVariant,
  EvaluationStatisticsInterval,
  EvaluationStatisticsVariant,
  MetricValueView,
} from "./api/evaluation";

export type EvaluationResultLocale = "en-US" | "zh-CN";

export function executionMetricInfo(name: string, locale: EvaluationResultLocale) {
  const zh = locale === "zh-CN";
  const scope = zh
    ? "仅适用于声明执行契约的工具、多步和交互题。先平均同题的可用重复结果，再对可用题目等权取平均。总体中各变体的同一题分开计。不可用或不适用不补零。执行契约只检查正向覆盖，不能证明终态正确、没有额外动作或执行安全。这些指标不代表业务达成，不改变 task_success。"
    : "Only for TOOL, MULTI_STEP and INTERACTIVE items with an execution contract. Average available repetitions per item, then weight available items equally. Each variant counts separately overall. Missing and inapplicable values are excluded. The contract checks positive coverage only. It cannot verify final state, rule out extra actions or establish safety. These metrics do not establish business success or change task_success.";
  switch (name) {
    case "verified_execution_recall":
      return {
        title: zh ? "目标执行成功覆盖率" : "Verified execution recall",
        hint: zh
          ? "每题按成功匹配的实际执行数除以要求数。核对工具、参数和指定轮次，每次执行只能匹配一项。旧指标 executed_tool_recall 只按工具名去重统计尝试。"
          : "Successful physical executions matched per item divided by requirements. Match tool, arguments and any specified turn once per execution. Legacy executed_tool_recall counts distinct tool names attempted.",
        scope,
      };
    case "execution_contract_met":
      return {
        title: zh ? "执行契约正向满足率" : "Positive execution contract fulfillment rate",
        hint: zh
          ? "单题所有要求均匹配成功且没有未知结果才记 1。仅尝试调用不足以满足契约。"
          : "An item scores 1 only when all requirements succeed and no outcome is unknown. Attempts alone do not qualify.",
        scope,
      };
    case "matched_subsequent_success_rate":
      return {
        title: zh ? "失败后同目标成功匹配率" : "Matched subsequent success rate",
        hint: zh
          ? "每题按匹配到后继成功的失败次数除以明确失败次数。仅在同一轮内按执行类型、工具和参数匹配后续步骤，写操作还须匹配逻辑动作 ID。每次成功最多匹配一次失败，不能证明重试因果。没有失败时不计为 0。"
          : "Per item, divide failures matched to a later success by definite failures. Match within the same turn by execution type, tool and arguments. Writes also require the same logical action ID. Each success matches at most one failure. This does not prove a causal retry. No failures does not imply zero.",
        scope,
      };
    default:
      return null;
  }
}

export function executionCoverage(details: MetricValueView["details"]) {
  const raw = details?.execution_coverage;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const { planned, available, missing, not_applicable } = raw as Record<string, unknown>;
  const count = (n: unknown): n is number => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
  if (!count(planned) || !count(available) || !count(missing) || !count(not_applicable) ||
      planned === 0 || available + missing + not_applicable !== planned) return null;
  return { planned, available, missing, not_applicable };
}

export function metricDisplayValue(metric: Pick<MetricValueView, "status" | "value">): string {
  if (metric.status !== "AVAILABLE" || metric.value == null) return "—";
  if (typeof metric.value === "number" && !Number.isFinite(metric.value)) return "—";
  return String(metric.value);
}

export type PairedCase = PairedSuccessReport["cases"][number];
export type PairFilter = "all" | "regression" | "improvement" | "incomplete";

export function matchesPair(row: PairedCase, filter: PairFilter): boolean {
  if (filter === "all") return true;
  if (filter === "incomplete") return row.matched_repetitions < row.planned_repetitions;
  if (!row.matched_repetitions || row.delta == null) return false;
  return filter === "regression" ? row.delta < 0 : row.delta > 0;
}

// The wire response carries the comparison identities even on matched_repetitions_v1.
type PairIdentity = { run_id: string; baseline_variant_id: string; candidate_variant_id: string };

export function pairIdentity(report: PairedSuccessReport & Partial<PairIdentity>, runId: string): PairIdentity | null {
  const { run_id, baseline_variant_id, candidate_variant_id } = report;
  if (run_id !== runId || typeof baseline_variant_id !== "string" || !baseline_variant_id ||
      typeof candidate_variant_id !== "string" || !candidate_variant_id ||
      baseline_variant_id === candidate_variant_id) return null;
  return { run_id, baseline_variant_id, candidate_variant_id };
}

type Trial = Pick<EvaluationCaseResult,
  "id" | "cost_amount" | "cost_currency" | "status" | "experiment_variant_id" | "repetition_index" |
  "case_execution_key" | "agent_run_id" | "failure_code" | "observed_agent_status" | "observed_agent_failure_code"
> & {
  safe_failure_message: null;
  score: number | null;
};
export type TrialPair = { baseline?: Trial; candidate?: Trial };

export async function indexPairedTrials(
  identity: PairIdentity,
  workspaceId: string,
  page: (offset: number) => Promise<{ total: number; items: EvaluationCaseResult[] }>,
  active: () => boolean,
) {
  const index = new Map<string, Map<number, TrialPair>>();
  const seen = new Set<string>();
  let total: number | undefined;
  do {
    const batch = await page(seen.size);
    if (!active()) return null;
    total ??= batch.total;
    if (!Number.isSafeInteger(total) || batch.total !== total || seen.size + batch.items.length > total ||
        (!batch.items.length && seen.size < total)) throw new Error("Invalid case page");
    for (const row of batch.items) {
      if (row.workspace_id !== workspaceId || row.experiment_run_id !== identity.run_id ||
          !row.id || seen.has(row.id)) throw new Error("Invalid case identity");
      seen.add(row.id);
      const side = row.experiment_variant_id === identity.baseline_variant_id ? "baseline" :
        row.experiment_variant_id === identity.candidate_variant_id ? "candidate" : null;
      if (!side || !row.case_key) continue;
      const trials = index.get(row.case_key) ?? new Map<number, TrialPair>();
      const n = row.repetition_index;
      const pair = trials.get(n) ?? {};
      if (!Number.isSafeInteger(n) || n < 0 || pair[side]) throw new Error("Ambiguous trial");
      const { id, cost_amount, cost_currency, status, task_success } = row;
      const score = task_success?.status === "AVAILABLE" && Number.isFinite(task_success.value)
        ? task_success.value : null;
      pair[side] = {
        id, cost_amount, cost_currency, status, score, repetition_index: n,
        experiment_variant_id: row.experiment_variant_id, case_execution_key: row.case_execution_key,
        agent_run_id: row.agent_run_id, failure_code: row.failure_code,
        observed_agent_status: row.observed_agent_status, observed_agent_failure_code: row.observed_agent_failure_code,
        safe_failure_message: null,
      };
      trials.set(n, pair);
      index.set(row.case_key, trials);
    }
  } while (seen.size < total);
  return index;
}

// Preserve projection order. Multiple calls can share an ordinal, and run IDs differ by design.
export function firstVisibleDifference(left: EvaluationCaseEvidenceStep[], right: EvaluationCaseEvidenceStep[]) {
  const fields = ["step_type", "tool_name", "policy_decision", "arguments_hash", "status", "error_code"] as const;
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    const field = fields.find(key => left[i][key] !== right[i][key]);
    if (field) return { position: i + 1, field };
  }
  return left.length === right.length ? null :
    { position: Math.min(left.length, right.length) + 1, field: "coverage" as const };
}

export type OrderedStatisticsVariant = {
  id: string;
  variant: EvaluationStatisticsVariant;
};

export type OrderedTaxonomyVariant = {
  id: string;
  variant: EvaluationFailureTaxonomyVariant;
};

export type TaskOutcomeCounts = {
  trialCount: number;
  knownTrialCount: number;
  successCount: number;
  failureCount: number;
  unknownTrialCount: number;
};

export type EvidenceLevelGuidance = {
  level: string | null;
  declared: boolean;
  guidance: string;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function displayVariantLabel(value: unknown, id: string): string {
  return typeof value === "string" && value.trim().length > 0 ? value : id;
}

function statisticsVariant(
  id: string,
  value: unknown,
): EvaluationStatisticsVariant | null {
  if (!isRecord(value)) return null;
  return {
    ...(value as unknown as EvaluationStatisticsVariant),
    variant_label: displayVariantLabel(value.variant_label, id),
  };
}

function taxonomyVariant(
  id: string,
  value: unknown,
): EvaluationFailureTaxonomyVariant | null {
  if (!isRecord(value)) return null;
  return {
    ...(value as unknown as EvaluationFailureTaxonomyVariant),
    variant_label: displayVariantLabel(value.variant_label, id),
  };
}

export function orderedStatisticsVariants(
  statistics: unknown,
): OrderedStatisticsVariant[] {
  if (!isRecord(statistics)) return [];
  const variants = statistics.variants;
  if (!isRecord(variants)) return [];
  return Object.entries(variants)
    .flatMap(([id, value]) => {
      const variant = statisticsVariant(id, value);
      return variant ? [{ id, variant }] : [];
    })
    .sort(
      (left, right) =>
        left.variant.variant_label.localeCompare(right.variant.variant_label) ||
        left.id.localeCompare(right.id),
    );
}

export function orderedTaxonomyVariants(
  taxonomy: unknown,
): OrderedTaxonomyVariant[] {
  if (!isRecord(taxonomy)) return [];
  const variants = taxonomy.variants;
  if (!isRecord(variants)) return [];
  return Object.entries(variants)
    .flatMap(([id, value]) => {
      const variant = taxonomyVariant(id, value);
      return variant ? [{ id, variant }] : [];
    })
    .sort(
      (left, right) =>
        left.variant.variant_label.localeCompare(right.variant.variant_label) ||
        left.id.localeCompare(right.id),
    );
}

export function orderedFailureCounts(counts: unknown): Array<[string, number]> {
  if (!isRecord(counts)) return [];
  return Object.entries(counts)
    .filter(
      (entry): entry is [string, number] =>
        typeof entry[1] === "number" &&
        Number.isInteger(entry[1]) &&
        entry[1] >= 0,
    )
    .sort(([left], [right]) => left.localeCompare(right));
}

/**
 * Preserve the backend's denominators. A malformed count is shown as
 * unavailable rather than guessed from another field.
 */
export function taskOutcomeCounts(
  variant: EvaluationStatisticsVariant,
): TaskOutcomeCounts | null {
  const counts = [
    variant.trial_count,
    variant.known_trial_count,
    variant.unknown_trial_count,
    variant.success_count,
  ];
  if (counts.some((value) => !Number.isInteger(value) || value < 0)) return null;
  if (variant.success_count > variant.known_trial_count) return null;
  if (variant.known_trial_count + variant.unknown_trial_count !== variant.trial_count) {
    return null;
  }
  return {
    trialCount: variant.trial_count,
    knownTrialCount: variant.known_trial_count,
    successCount: variant.success_count,
    failureCount: variant.known_trial_count - variant.success_count,
    unknownTrialCount: variant.unknown_trial_count,
  };
}

export function usableInterval(
  interval: unknown,
): EvaluationStatisticsInterval | null {
  if (!isRecord(interval)) return null;
  const method = interval.method;
  const lower = interval.lower;
  const upper = interval.upper;
  if (typeof method !== "string") return null;
  if (typeof lower !== "number" || typeof upper !== "number") return null;
  if (!Number.isFinite(lower) || !Number.isFinite(upper)) return null;
  if (lower < 0 || upper > 1 || lower > upper) return null;
  return { ...interval, method, lower, upper } as EvaluationStatisticsInterval;
}

export function runExecutionSucceededWithoutTaskSuccess(
  runStatus: string | null | undefined,
  variant: EvaluationStatisticsVariant,
): boolean {
  return (
    runStatus === "SUCCEEDED" &&
    variant.known_trial_count > 0 &&
    variant.success_rate === 0
  );
}

export function evidenceLevelGuidance(
  evidenceLevel: string | null | undefined,
  locale: EvaluationResultLocale,
): EvidenceLevelGuidance {
  const zh = locale === "zh-CN";
  if (!evidenceLevel) {
    return {
      level: null,
      declared: false,
      guidance: zh
        ? "该响应未记录证据等级；页面不会据此推断更高等级。"
        : "This response did not record an evidence level. The UI does not infer a stronger one.",
    };
  }
  switch (evidenceLevel) {
    case "DETERMINISTIC_CONFORMANCE":
      return {
        level: evidenceLevel,
        declared: true,
        guidance: zh
          ? "创建者声明的确定性一致性夹具证据，不代表模型准确率或生产表现。"
          : "Creator-declared deterministic conformance fixture evidence; it is not model accuracy or production performance.",
      };
    case "CONTROLLED_SIMULATION":
      return {
        level: evidenceLevel,
        declared: true,
        guidance: zh
          ? "创建者声明的受控模拟/provider 条件证据，不能据此声明开放生产环境表现。"
          : "Creator-declared evidence from controlled simulation/provider conditions; it does not establish open production behavior.",
      };
    case "REAL_PROVIDER":
      return {
        level: evidenceLevel,
        declared: true,
        guidance: zh
          ? "创建者声明的真实 provider 证据；样本仍不覆盖所有实例或生产分布。"
          : "Creator-declared real-provider evidence; the sample does not cover every provider instance or the production distribution.",
      };
    case "PRODUCTION_SAMPLE":
      return {
        level: evidenceLevel,
        declared: true,
        guidance: zh
          ? "创建者声明的生产样本证据；适用范围仍限于已采样时段与人群。"
          : "Creator-declared production-sample evidence; conclusions remain limited to the sampled period and population.",
      };
    default:
      return {
        level: evidenceLevel,
        declared: false,
        guidance: zh
          ? "后端返回了无法识别的证据等级；页面原样显示，不自动提升。"
          : "The backend returned an unrecognized evidence level. It is shown verbatim and is not upgraded.",
      };
  }
}

export function kOneLimitation(locale: EvaluationResultLocale): string {
  return locale === "zh-CN"
    ? "K=1：pass^k 只反映单次 trial 的完成情况，不能作为稳定性或可重复性证据。"
    : "K=1: pass^k reflects one trial only and is not evidence of stability or repeatability.";
}

export function literalConsistencyLimitation(locale: EvaluationResultLocale): string {
  return locale === "zh-CN"
    ? "字面一致只表示该完整 case 的全部 K 次 trial 都成功且 K 次输出 hash 相同，不等同于语义正确。"
    : "Literal consistency means every one of the case's K trials succeeded and all K output hashes are identical; it does not establish semantic correctness.";
}

export function taskOutcomeUnavailableReason(
  variant: EvaluationStatisticsVariant,
  locale: EvaluationResultLocale,
): string | null {
  const successRate: unknown = variant.success_rate;
  if (typeof successRate === "number" && Number.isFinite(successRate)) return null;
  if (successRate === undefined) {
    return locale === "zh-CN"
      ? "旧版本响应缺少 success_rate；页面未将其按 0 处理。"
      : "This older response did not include success_rate; the UI does not treat it as zero.";
  }
  if (successRate !== null) {
    return locale === "zh-CN"
      ? "success_rate 不是有限数值；页面未据此推导结果。"
      : "success_rate is not a finite number; the UI does not infer a result from it.";
  }
  if (variant.known_trial_count === 0) {
    return locale === "zh-CN"
      ? "known_trial_count 为 0，因此 success_rate 不可用。"
      : "known_trial_count is 0, so success_rate is unavailable.";
  }
  return locale === "zh-CN"
    ? "后端返回 success_rate=null；页面未将其按 0 处理。"
    : "The backend returned success_rate=null; the UI does not treat it as zero.";
}

export function passHatKUnavailableReason(
  variant: EvaluationStatisticsVariant,
  locale: EvaluationResultLocale,
): string | null {
  const passHatK: unknown = variant.pass_hat_k;
  if (typeof passHatK === "number" && Number.isFinite(passHatK)) return null;
  if (passHatK === undefined) {
    return locale === "zh-CN"
      ? "旧版本响应缺少 pass_hat_k；页面未将其按 0 处理。"
      : "This older response did not include pass_hat_k; the UI does not treat it as zero.";
  }
  if (passHatK !== null) {
    return locale === "zh-CN"
      ? "pass_hat_k 不是有限数值；页面未据此推导可靠性。"
      : "pass_hat_k is not a finite number; the UI does not infer reliability from it.";
  }
  if (variant.complete_case_count === 0) {
    return locale === "zh-CN"
      ? `没有 K=${variant.k} 的完整 case，因此 pass_hat_k 不可用。`
      : `No complete case has K=${variant.k} trials, so pass_hat_k is unavailable.`;
  }
  return locale === "zh-CN"
    ? "后端返回 pass_hat_k=null；页面未将其按 0 处理。"
    : "The backend returned pass_hat_k=null; the UI does not treat it as zero.";
}
