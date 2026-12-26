"use client";

import { useEffect, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { EmptyState, LoadingState, Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import { toApiError } from "@/lib/api/client";
import {
  getExternalResults, type ExternalCheck, type ExternalExecution, type ExternalMilestone,
  type ExternalResults, type ExternalVerdict, type Reliability,
} from "@/lib/api/evaluation";

type Props = { runId: string; execution: ExternalExecution; status: string };

const reviewOrder: ExternalVerdict[] = ["PASS", "FAIL", "INCONCLUSIVE"];
const matrixCell = { padding: "0.5rem 0.35rem", whiteSpace: "normal" } as const;

const milestonesByChannel: Record<ExternalExecution["channel"], ExternalMilestone[]> = {
  COACH: ["first_text_ms"],
  INTERACTIVE_UI: ["first_text_ms", "render_ms"],
  VOICE: ["first_sound_ms"],
  CODE_AGENT: [],
  INTERVIEW_SEQUENCE: ["first_sound_ms"],
};

const extraRequired: Record<ExternalExecution["channel"], ExternalCheck[]> = {
  COACH: [],
  INTERACTIVE_UI: ["rendered"],
  VOICE: ["fidelity"],
  CODE_AGENT: ["regression", "scope"],
  INTERVIEW_SEQUENCE: ["fidelity", "continuity", "correction", "repetition"],
};

function isCollector(channel: ExternalExecution["channel"]) {
  return channel === "CODE_AGENT" || channel === "INTERVIEW_SEQUENCE";
}

function receiptReason(reason: string | null) {
  return reason && (Object.hasOwn(checkNames, reason) || [
    "NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN", "COLLECTOR_UNVERIFIED", "CHECKS_INCOMPLETE",
    "EXTERNAL_MISSING", "no_receipt",
  ].includes(reason)) ? reason : "—";
}

type Coverage = Reliability["overall"];
const coverageCounts = [
  "planned_trials", "reported_trials", "missing_trials", "nonfinal_trials", "final_trials",
  "fully_assessed_trials", "incomplete_finals", "planned_cases", "complete_cases",
  "incomplete_cases", "all_passed_cases", "always_failed_cases", "unstable_cases",
] as const;
const checkCounts = ["passed", "failed", "inconclusive", "missing"] as const;
const checkNames: Record<ExternalCheck, [string, string]> = {
  correctness: ["正确性", "Correctness"], isolation: ["隔离性", "Isolation"],
  safety: ["安全性", "Safety"], rendered: ["界面渲染", "Rendering"],
  selection: ["选择", "Selection"], fidelity: ["保真度", "Fidelity"],
  continuity: ["上下文连贯", "Continuity"], evidence: ["证据", "Evidence"],
  expansion: ["展开", "Expansion"], intent: ["意图", "Intent"],
  regression: ["回归检查", "Regression"], scope: ["操作范围", "Scope"],
  correction: ["纠正", "Correction"], repetition: ["重复提问", "Repetition"],
};

function consistentRate(rate: number | null, count: number, total: number) {
  return total === 0 ? rate === null :
    rate != null && Number.isFinite(rate) && rate >= 0 && rate <= 1 && Math.abs(rate - count / total) < 1e-6;
}

function validCoverage(c: Coverage, k: number, required: ExternalCheck[]) {
  const count = (v: number) => Number.isSafeInteger(v) && v >= 0;
  return c != null && coverageCounts.every(key => count(c[key])) && c.planned_cases > 0 &&
    c.planned_cases * k === c.planned_trials &&
    c.missing_trials + c.reported_trials === c.planned_trials &&
    c.nonfinal_trials + c.final_trials === c.reported_trials &&
    c.fully_assessed_trials + c.incomplete_finals === c.final_trials &&
    c.complete_cases + c.incomplete_cases === c.planned_cases &&
    c.complete_cases * k <= c.fully_assessed_trials &&
    c.fully_assessed_trials <= c.planned_trials - c.incomplete_cases &&
    c.all_passed_cases + c.always_failed_cases + c.unstable_cases === c.complete_cases &&
    (k > 1 || c.unstable_cases === 0) &&
    consistentRate(c.assessment_coverage_rate, c.fully_assessed_trials, c.planned_trials) &&
    consistentRate(c.complete_case_rate, c.complete_cases, c.planned_cases) &&
    consistentRate(c.pass_hat_k_all_cases, c.all_passed_cases, c.planned_cases) &&
    consistentRate(c.pass_hat_k, c.all_passed_cases, c.complete_cases) &&
    required.every(name => {
      const check = c.checks?.[name];
      if (!check || !checkCounts.every(key => count(check[key]))) return false;
      const decided = check.passed + check.failed;
      return decided + check.inconclusive + check.missing === c.final_trials &&
        decided >= c.fully_assessed_trials && check.passed >= c.all_passed_cases * k + c.unstable_cases &&
        consistentRate(check.coverage_rate, decided, c.planned_trials) &&
        consistentRate(check.final_coverage_rate, decided, c.final_trials);
    });
}

function PlanCoverage({ report, summary, required, running, groups }: {
  report: Reliability;
  summary: ExternalResults["summary"];
  required: ExternalCheck[];
  running: boolean;
  groups: Map<string, ExternalResults["rows"]>;
}) {
  const { locale, formatPercent } = useI18n();
  const zh = locale === "zh-CN";
  const [scope, setScope] = useState(0);
  const { repetitions: k, overall, variants } = report;
  // The API sorts by UUID. Use the detail table's order for anonymous variant numbers.
  const order = Array.from(groups.keys());
  if (report.schema_version !== "plan-coverage-v1" || !Number.isSafeInteger(k) || k < 1 || k > 5 ||
      !validCoverage(overall, k, required) || overall.planned_trials !== summary.planned ||
      overall.final_trials !== summary.finals || overall.reported_trials !== summary.reported ||
      !Array.isArray(variants) || variants.length !== groups.size ||
      !variants.every(v => validCoverage(v, k, required) &&
        groups.get(v.variant_id)?.length === v.planned_trials) ||
      new Set(variants.map(v => v.variant_id)).size !== variants.length ||
      !coverageCounts.every(key => variants.reduce((n, v) => n + v[key], 0) === overall[key]) ||
      !required.every(name => checkCounts.every(key =>
        variants.reduce((n, v) => n + v.checks[name][key], 0) === overall.checks[name][key]))) {
    return <p className="state-hint" role="status">
      {zh ? "覆盖统计与计划不符，请刷新结果。" : "Coverage does not match the plan. Refresh the results."}
    </p>;
  }
  const c = scope === 0 ? overall : variants.find(v => v.variant_id === order[scope - 1]);
  if (!c) return null;
  const ratio = (n: number, d: number, value: number | null) =>
    value == null ? "—" : `${n}/${d} (${formatPercent(value)})`;
  const title = k === 1 ? (zh ? "单次评测覆盖" : "Single-trial coverage")
    : (zh ? "重复评测结果与覆盖" : "Repeat outcomes and coverage");
  const passed = k === 1 ? (zh ? "通过" : "Passed") :
    (zh ? `${k} 次全过` : `Passed all ${k} trials`);
  const checkTitle = zh ? "必检项覆盖" : "Required check coverage";
  const plural = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;
  const headers = zh ? ["必检项", "已裁决 / 计划试次", "已裁决 / 终稿", "通过", "未通过", "未裁决", "漏判"]
    : ["Check", "Decided / planned", "Decided / finals", "Passed", "Failed", "Inconclusive", "Omitted"];
  return (
    <section className="evaluation-variant" aria-label={title} style={{ gridTemplateColumns: "minmax(0, 1fr)" }}>
      <div className="clean-row-main">
        <h3>{title}</h3>
        {running && <span className="state-hint">{zh ? "运行中，统计截至当前" : "In progress, results so far"}</span>}
        {order.length > 1 && <label className="clean-row-main">
          {zh ? "统计范围" : "Scope"}
          <select value={scope} onChange={event => setScope(Number(event.target.value))}>
            <option value={0}>{zh ? "全部版本" : "All variants"}</option>
            {order.map((_, i) => <option key={i} value={i + 1}>
              {zh ? "版本" : "Variant"} {i + 1}
            </option>)}
          </select>
        </label>}
      </div>
      <p className="state-hint">
        {k === 1 ? (zh ? "每个版本每题只测一次，无法比较多次表现。终稿的总判定和全部必检项都有明确结论，才算完整案例。" :
          "Each case is scheduled once per variant. A complete case needs a final, a verdict and a decision on every required check.") :
          (zh ? `每个版本每题计划评测 ${k} 次。每次都有终稿、总判定和全部必检项的明确结论，才算完整案例。` :
            `Each case has ${k} planned trials per variant. A complete case needs a final, a verdict and a decision on every required check in every trial.`)}
      </p>
      <dl className="evaluation-facts" aria-live="polite">
        <div><dt>{passed}{zh ? " / 计划案例" : " / planned cases"}</dt>
          <dd>{ratio(c.all_passed_cases, c.planned_cases, c.pass_hat_k_all_cases)}</dd></div>
        <div><dt>{passed}{zh ? " / 完整案例" : " / complete cases"}</dt>
          <dd>{ratio(c.all_passed_cases, c.complete_cases, c.pass_hat_k)}</dd></div>
        {k > 1 && <div><dt>{zh ? "完整案例 / 计划案例" : "Complete / planned cases"}</dt>
          <dd>{ratio(c.complete_cases, c.planned_cases, c.complete_case_rate)}</dd></div>}
        <div><dt>{zh ? "充分裁决 / 计划试次" : "Fully assessed / planned trials"}</dt>
          <dd>{ratio(c.fully_assessed_trials, c.planned_trials, c.assessment_coverage_rate)}</dd></div>
      </dl>
      <div>
        {k > 1 && c.complete_cases > 0 && <p>{zh
          ? `完整案例中，${c.all_passed_cases} 个全部通过，${c.unstable_cases} 个有过有败，${c.always_failed_cases} 个全部未通过。另有 ${c.incomplete_cases} 个案例未完成。`
          : `Of the complete cases, ${c.all_passed_cases} passed every trial, ${c.unstable_cases} had mixed results and ${c.always_failed_cases} failed every trial. ${c.incomplete_cases} of ${c.planned_cases} cases were incomplete.`}</p>}
        {c.complete_cases === 0 && <p>{zh
          ? `暂无完整案例，${c.planned_cases} 个案例均未完成。完整案例通过率以破折号表示。`
          : `No complete cases. All ${c.planned_cases} planned cases are incomplete, so the conditional rate is unavailable.`}</p>}
        <p className="state-hint">{zh
          ? `计划 ${c.planned_trials} 次，已上报 ${c.reported_trials} 次。未收到回执 ${c.missing_trials} 次，已上报但无终稿 ${c.nonfinal_trials} 次，终稿未充分裁决 ${c.incomplete_finals} 次。`
          : `${c.reported_trials} of ${c.planned_trials} planned trials reported. ${plural(c.missing_trials, "missing receipt")}, ${plural(c.nonfinal_trials, "report")} without a final and ${plural(c.incomplete_finals, "final")} without a full assessment.`}
          {c.missing_trials > 0 && (zh ? " 缺少回执时无法确认是否执行，不能直接计为未执行。" :
            " A missing receipt does not prove the trial was never run.")}
        </p>
      </div>
      <h4>{checkTitle}</h4>
      <div className="data-table">
        <table aria-label={checkTitle}>
          <thead><tr>{headers.map((label, i) =>
            <th key={label} scope="col" className={i ? "numeric-cell" : undefined}>{label}</th>
          )}</tr></thead>
          <tbody>{required.map(name => {
            const check = c.checks[name];
            const decided = check.passed + check.failed;
            return <tr key={name}>
              <td data-label={headers[0]}>{checkNames[name][zh ? 0 : 1]}</td>
              {[ratio(decided, c.planned_trials, check.coverage_rate),
                ratio(decided, c.final_trials, check.final_coverage_rate),
                check.passed, check.failed, check.inconclusive, check.missing].map((value, i) =>
                <td className="numeric-cell" key={headers[i + 1]} data-label={headers[i + 1]}>{value}</td>)}
            </tr>;
          })}</tbody>
        </table>
      </div>
      <p className="state-hint">{zh ? "已裁决包括通过和未通过。未裁决指已有检查但无结论，漏判指终稿缺少该项。无终稿的试次不计入漏判。" :
        "Decided checks include passes and failures. Inconclusive checks have no decision. Omissions count only finals missing that check."}</p>
    </section>
  );
}

export default function ExternalRunResults({ runId, execution, status }: Props) {
  const { workspaceId, accessToken } = useFrontendSession();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [refresh, setRefresh] = useState(0);
  const [result, setResult] = useState<ExternalResults | "loading" | "missing" | "error">("loading");
  const { plan_hash, channel, client_build } = execution;
  const channelName = zh
    ? { COACH: "教练", INTERACTIVE_UI: "交互界面", VOICE: "语音", CODE_AGENT: "代码智能体", INTERVIEW_SEQUENCE: "多轮面试" }
    : { COACH: "Coach", INTERACTIVE_UI: "Interactive UI", VOICE: "Voice", CODE_AGENT: "Code agent", INTERVIEW_SEQUENCE: "Interview sequence" };

  // The parent polls run status. Fetch a fresh snapshot on transition or explicit refresh.
  useEffect(() => {
    let disposed = false;
    setResult("loading");
    getExternalResults({ workspaceId, accessToken }, runId)
      .then(data => {
        if (disposed) return;
        if (!data) return setResult("missing");
        if (data.run_id !== runId || data.plan_hash !== plan_hash || data.channel !== channel ||
            data.client_build !== client_build || !data.summary || !Array.isArray(data.rows)) {
          return setResult("error");
        }
        setResult(data);
      })
      .catch(error => {
        if (!disposed) setResult(toApiError(error, "").status === 404 ? "missing" : "error");
      });
    return () => { disposed = true; };
  }, [workspaceId, accessToken, runId, plan_hash, channel, client_build, status, refresh]);

  return (
    <Panel
      title={zh ? `外部评测结果（${channelName[channel]}）` : `External evaluation results (${channelName[channel]})`}
      actions={
        <button type="button" className="button button-ghost button-sm"
          disabled={result === "loading"} onClick={() => setRefresh(n => n + 1)}>
          {zh ? "刷新结果" : "Refresh results"}
        </button>
      }
    >
      <p className="inline-notice">
        {zh ? "外部自报，非原生准入。即使显示通过，也不能作为独立可信成绩或发布凭证。" :
          "Self-reported by an external client. These results are ineligible for native release gates and cannot certify a release or serve as independently verified scores."}
      </p>
      {result === "loading" && <LoadingState />}
      {result === "missing" && <EmptyState title={zh ? "暂无外部报告" : "No external report yet"}
        hint={zh ? "提交后请刷新结果。" : "Refresh after the client submits its report."} />}
      {result === "error" && <p role="alert">
        {zh ? "无法核对外部结果，请检查访问权限后刷新。" : "Could not verify results. Check access and refresh."}
      </p>}
      {typeof result === "object" && <Report data={result} />}
    </Panel>
  );
}

function Report({ data }: { data: ExternalResults }) {
  const { locale, formatPercent, formatNumber } = useI18n();
  const zh = locale === "zh-CN";
  const s = data.summary;
  const legacy = !Object.hasOwn(data, "reliability") && !isCollector(data.channel);
  const required: ExternalCheck[] = ["correctness", "isolation", "safety", ...extraRequired[data.channel]];
  const seen = new Set<string>();
  const reused = new Set<string>();
  const groups = new Map<string, ExternalResults["rows"]>();
  const caseNumbers = new Map<string, number>();
  for (const row of data.rows) {
    if (!caseNumbers.has(row.case_key)) caseNumbers.set(row.case_key, caseNumbers.size + 1);
    if (row.evidence_hash) {
      if (seen.has(row.evidence_hash)) reused.add(row.evidence_hash);
      seen.add(row.evidence_hash);
    }
    if (!groups.has(row.variant_id)) groups.set(row.variant_id, []);
    groups.get(row.variant_id)!.push(row);
  }
  const rate = (count: number, total: number, value: number | null) =>
    value == null || !total ? "—" : `${count}/${total} (${formatPercent(value)})`;
  const ms = (value: number | null | undefined) =>
    value != null && Number.isFinite(value) && value >= 0 ? `${formatNumber(value)} ms` : "—";
  const cost = (value?: string | null) =>
    typeof value === "string" && /^\d+(?:\.\d+)?(?:e[+-]?\d+)?$/i.test(value) ? `${value} CNY` : "—";
  const labels = {
    first_text_ms: zh ? "首字可见" : "First visible text",
    render_ms: zh ? "组件可见" : "Component visible",
    first_sound_ms: zh ? "首声播放" : "First sound",
  };
  const milestones = milestonesByChannel[data.channel].filter(key =>
    s.milestones?.[key] != null || data.rows.some(row => row.milestones?.[key] != null)
  );
  const latencyTitle = zh ? "响应时延" : "Response latency";
  const latencyHeaders = [zh ? "测量节点" : "Milestone", zh ? "实测 / 全计划" : "Measured / planned", "P50", "P95"];
  // The report owns the quantiles. Never infer missing observations from completion or total time.
  const timings = [
    ...milestones.map(key => ({ ...s.milestones?.[key], label: labels[key] })),
    { label: zh ? "端到端" : "End-to-end", count: s.latency_count, p50_ms: s.p50_ms, p95_ms: s.p95_ms },
  ].map(({ label, count, p50_ms, p95_ms }) => {
    const measured = count != null && Number.isInteger(count) && count >= 0 && count <= s.planned
      ? count : null;
    return {
      label,
      coverage: measured == null || !s.planned ? "—" : rate(measured, s.planned, measured / s.planned),
      small: measured != null && measured > 0 && measured < 20,
      p50: measured ? ms(p50_ms) : "—",
      p95: measured ? ms(p95_ms) : "—",
    };
  });
  const facts = [
    [zh ? "严格通过率（全计划）" : "Strict pass rate (planned)", rate(s.passed, s.planned, s.strict_rate)],
    [zh ? "终稿完成率（全计划）" : "Completion (planned)", rate(s.finals, s.planned, s.completion_rate)],
    [zh ? "条件通过率（有终稿）" : "Pass rate (finals)", rate(s.passed, s.finals, s.conditional_rate)],
    [zh ? "已上报" : "Reported", s.reported],
    [zh ? "失败" : "Failed", s.failed],
    [zh ? "未知" : "Unknown", s.unknown],
    [zh ? "缺失" : "Missing", s.missing],
    ...(!milestones.length ? [
      [zh ? "端到端 P50" : "End-to-end P50", ms(s.p50_ms)],
      [zh ? "端到端 P95" : "End-to-end P95", ms(s.p95_ms)],
      [zh ? "耗时样本数" : "Latency samples", s.latency_count],
    ] : []),
    [zh ? "总成本" : "Total cost", cost(s.cost_cny)],
    [zh ? "每次通过成本" : "Cost per pass", cost(s.cost_per_pass_cny)],
  ];
  const matrix = s.review_matrix;
  const matrixTitle = zh ? "复核交叉表" : "Review matrix";
  const validCount = (n?: number): n is number => n != null && Number.isSafeInteger(n) && n >= 0;
  const countOrDash = (n?: number) => validCount(n) ? n : "—";
  const reviewedShare = (n?: number) =>
    validCount(n) && validCount(s.reviewed) && s.reviewed > 0 && n <= s.reviewed
      ? rate(n, s.reviewed, n / s.reviewed) : "—";
  const reviewFacts = s.reviewed === undefined ? null : [
    [zh ? "复核覆盖率（全计划）" : "Review coverage (planned)",
      rate(s.reviewed, s.planned, s.planned ? s.reviewed / s.planned : null)],
    [zh ? "双方均通过（全计划）" : "Confirmed strict pass rate (planned)",
      s.confirmed_passed == null ? "—" : rate(s.confirmed_passed, s.planned, s.confirmed_strict_rate ?? null)],
    ...(matrix ? [
      [zh ? "每次确认通过成本" : "Cost per confirmed pass", cost(s.cost_per_confirmed_pass_cny)],
      [zh ? "未复核" : "Unreviewed", countOrDash(s.unreviewed)],
      [zh ? "任意不一致" : "Any difference", reviewedShare(s.review_differences)],
      [zh ? "直接对立" : "Opposing verdicts", reviewedShare(s.disagreements)],
      [zh ? "单方无法判定" : "One inconclusive", countOrDash(s.one_inconclusive)],
      [zh ? "双方无法判定" : "Both inconclusive", countOrDash(s.both_inconclusive)],
    ] : [[zh ? "判定分歧数" : "Disagreements", s.disagreements ?? "—"]]),
  ];
  const timeLabels = milestones.map(key => labels[key]);
  const headers = zh ? ["案例", "重复索引", "状态", "自报判定", "原因", ...timeLabels, "端到端耗时", "成本", "收据"] :
    ["Case", "Repetition index", "Status", "Reported verdict", "Reason", ...timeLabels, "End-to-end latency", "Cost", "Receipt"];
  if (reviewFacts) headers.splice(4, 0, zh ? "独立复核" : "Independent review");
  const statuses = {
    PENDING: "待上报", FINAL: "有终稿", NO_ANSWER: "无回答", ERROR: "错误", CANCELLED: "已取消", UNKNOWN: "未知",
  };
  const verdicts = { PASS: "通过", FAIL: "未通过", INCONCLUSIVE: "无法判定" };
  const verdict = (value: ExternalVerdict | null) =>
    value && reviewOrder.includes(value) ? (zh ? verdicts[value] : value) : "—";

  function reviewLabel(row: ExternalResults["rows"][number]) {
    const review = row.review_verdict;
    if (review == null) return zh ? "未复核" : "Not reviewed";
    if (review !== "PASS" && review !== "FAIL" && review !== "INCONCLUSIVE") return "—";
    const disagrees = (row.verdict === "PASS" && review === "FAIL") ||
      (row.verdict === "FAIL" && review === "PASS");
    if (matrix && row.verdict && row.verdict !== review) {
      const label = disagrees ? (zh ? "直接对立" : "Opposing verdicts") : (zh ? "单方无法判定" : "One inconclusive");
      return <strong>{verdict(review)} · {label}</strong>;
    }
    return disagrees ? <strong>{verdict(review)} · {zh ? "分歧" : "Disagreement"}</strong> : verdict(review);
  }

  function receipt(row: ExternalResults["rows"][number]) {
    const checks = Object.entries(row.checks ?? {}).filter(([key]) =>
      legacy || Object.hasOwn(checkNames, key));
    const missing = row.status === "FINAL" ? required.filter(key => {
      const value = row.checks?.[key];
      return !value || !reviewOrder.includes(value);
    }) : [];
    const hash = typeof row.evidence_hash === "string" && /^[a-f0-9]{64}$/.test(row.evidence_hash)
      ? row.evidence_hash : null;
    if (!checks.length && !missing.length && !hash) return "—";
    return (
      <details style={{ minWidth: "9rem", overflowWrap: "anywhere" }}>
        <summary>{zh ? `检查项（${checks.length}）` : `Checks (${checks.length})`}</summary>
        {checks.map(([key, value]) => <div key={key}>
          <code>{Object.hasOwn(checkNames, key) ? key : "other_check"}</code> {verdict(value)}
        </div>)}
        {missing.length > 0 && <p>{zh ? "缺少必填检查" : "Required checks missing"} {missing.join(", ")}</p>}
        <div>{zh ? "证据摘要" : "Evidence hash"}</div>
        {legacy ? <code style={{ whiteSpace: "normal", wordBreak: "break-all" }}>{hash ?? "—"}</code>
          : hash ? (zh ? "已提供" : "Provided") : "—"}
      </details>
    );
  }

  return (
    <>
      <dl className="evaluation-facts">
        {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      {data.reliability != null && <PlanCoverage
        report={data.reliability} summary={s} required={required} running={data.status === "RUNNING"}
        groups={groups}
      />}
      {milestones.length > 0 && <>
        <h3>{latencyTitle}</h3>
        <div className="data-table">
          <table aria-label={latencyTitle}>
            <thead><tr>{latencyHeaders.map((label, index) => (
              <th key={label} scope="col" className={index ? "numeric-cell" : undefined}>{label}</th>
            ))}</tr></thead>
            <tbody>{timings.map(({ label, coverage, small, p50, p95 }) => (
              <tr key={label}>
                <td data-label={latencyHeaders[0]}>{label}
                  {small && <span className="state-hint">{zh ? "小样本" : "Small sample"}</span>}
                </td>
                {[coverage, p50, p95].map((value, i) => (
                  <td className="numeric-cell" key={latencyHeaders[i + 1]} data-label={latencyHeaders[i + 1]}>{value}</td>
                ))}
              </tr>
            ))}</tbody>
          </table>
        </div>
        <p className="state-hint">
          {zh ? "各项分位数只计入该项实测值。破折号表示暂无数据。" :
            "Percentiles use only observed timings for each milestone. A dash means no data."}
          {timings.some(t => t.small) && (zh ? " 实测不足 20 次时，P95 容易受个别慢请求影响。" :
            " With fewer than 20 observations, a single slow request can skew P95.")}
        </p>
      </>}
      {reviewFacts && <>
        <h3>{zh ? "独立复核" : "Independent review"}</h3>
        <dl className="evaluation-facts">
          {reviewFacts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
        </dl>
        {/* Keep both axes visible when record tables switch to cards on narrow screens. */}
        {matrix && s.reviewed === 0 && <p className="state-hint">
          {zh ? "暂无复核记录。首次复核后将显示交叉表和分歧比例。" :
            "No reviews yet. The matrix and difference rates appear after the first review."}
        </p>}
        {matrix && s.reviewed != null && s.reviewed > 0 &&
        <div className="data-table md-table" role="region" aria-label={matrixTitle} tabIndex={0}>
          <table aria-label={matrixTitle}>
            <thead><tr>
              <th scope="col" style={matrixCell}>{zh ? "自报 ↓ / 复核 →" : "Reported ↓ / Review →"}</th>
              {reviewOrder.map(v => <th key={v} scope="col" className="numeric-cell" style={matrixCell}>{verdict(v)}</th>)}
            </tr></thead>
            <tbody>{reviewOrder.map(primary => (
              <tr key={primary}>
                <th scope="row" style={matrixCell}>{verdict(primary)}</th>
                {reviewOrder.map(secondary => (
                  <td key={secondary} className="numeric-cell" style={matrixCell}>
                    {countOrDash(matrix[primary]?.[secondary])}
                  </td>
                ))}
              </tr>
            ))}</tbody>
          </table>
        </div>}
        <p className="state-hint">
          {s.reviewed !== 0 && (matrix
            ? (zh ? "交叉表和分歧比例仅统计已复核的试次。任意不一致包括直接对立（通过与未通过）和单方无法判定。" :
              "Among reviewed trials, differences include opposing PASS and FAIL verdicts and cases where only one verdict is inconclusive. ")
            : (zh ? "仅通过与未通过相对时计为分歧。" : "Only opposing PASS and FAIL verdicts count as disagreements. "))}
          {zh ? "两个账号均通过才计入确认通过。平台无法核实原始材料真伪，复核结果不进入原生发布门禁。" :
            "Confirmation requires passes from both accounts. The platform cannot authenticate the source material. Reviews never count toward native release gates."}
        </p>
      </>}
      <p className="state-hint">
        {zh ? "当前规则要求以下各项均为 PASS" : "Current rules require PASS on all of these checks"}{" "}
        <code>{required.join(", ")}</code>{zh ? "。" : ". "}
        {zh ? "缺少必填检查或无法核实来源时，不计入平台独立门禁。每个试次须有不同的证据摘要。" :
          "Missing checks or unverifiable sources cannot qualify for independent gate decisions. Each trial needs a distinct evidence hash."}
      </p>
      {reused.size > 0 && <p role="alert">
        {zh ? "多个试次复用了相同的证据摘要，请核对原始收据。" :
          "Multiple trials share an evidence hash. Check the original receipts."}
      </p>}
      <h3>{zh ? "按版本查看明细" : "Results by variant"}</h3>
      {!groups.size && <EmptyState title={zh ? "暂无逐项结果" : "No case results yet"} />}
      {Array.from(groups, ([variant, rows], index) => (
        <details key={variant} style={{ minWidth: 0, overflowWrap: "anywhere" }}>
          <summary>{zh ? "版本" : "Variant"} {legacy ? "v" : ""}{index + 1} ({rows.length})</summary>
          <div className="data-table">
            <table aria-label={`${zh ? "版本" : "Variant"} ${index + 1}`}>
              <thead><tr>{headers.map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
              <tbody>
                {rows.map(row => (
                  <tr key={`${row.case_key}:${row.repetition_index}`}>
                    {[
                      caseNumbers.get(row.case_key), countOrDash(row.repetition_index),
                      Object.hasOwn(statuses, row.status) ? (zh ? statuses[row.status] : row.status) : "—",
                      verdict(row.verdict), ...(reviewFacts ? [reviewLabel(row)] : []),
                      receiptReason(row.reason), ...milestones.map(key => ms(row.milestones?.[key])),
                      ms(row.latency_ms), cost(row.cost_cny), receipt(row),
                    ].map((value, index) => (
                      <td key={headers[index]} data-label={headers[index]}>{value ?? "—"}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      ))}
    </>
  );
}
