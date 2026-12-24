"use client";

import { useEffect, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { EmptyState, LoadingState, Panel } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import { useI18n } from "@/i18n/provider";
import { toApiError } from "@/lib/api/client";
import {
  getExternalResults, type ExternalCheck, type ExternalExecution, type ExternalMilestone, type ExternalResults, type ExternalVerdict,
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

const collectorChecks = new Set<string>([
  "correctness", "isolation", "safety", "rendered", "selection", "fidelity", "continuity",
  "evidence", "expansion", "intent", "regression", "scope", "correction", "repetition",
] satisfies ExternalCheck[]);

function collectorReason(reason: string | null) {
  return reason && (collectorChecks.has(reason) || [
    "NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN", "COLLECTOR_UNVERIFIED", "CHECKS_INCOMPLETE",
  ].includes(reason)) ? reason : "—";
}

export default function ExternalRunResults({ runId, execution, status }: Props) {
  const { workspaceId, accessToken } = useFrontendSession();
  const { locale, formatDateTime } = useI18n();
  const zh = locale === "zh-CN";
  const [refresh, setRefresh] = useState(0);
  const [result, setResult] = useState<ExternalResults | "loading" | "missing" | "error">("loading");
  const { plan_hash, channel, client_build, expires_at, method_hash } = execution;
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
      {!isCollector(channel) && <TechnicalDetails value={{
        channel, client_build, expires_at: formatDateTime(expires_at), plan_hash, method_hash,
      }} />}
    </Panel>
  );
}

function Report({ data }: { data: ExternalResults }) {
  const { locale, formatPercent, formatNumber } = useI18n();
  const zh = locale === "zh-CN";
  const s = data.summary;
  const collector = isCollector(data.channel);
  const required: ExternalCheck[] = ["correctness", "isolation", "safety", ...extraRequired[data.channel]];
  const seen = new Set<string>();
  const reused = new Set<string>();
  const groups = new Map<string, ExternalResults["rows"]>();
  const caseNumbers = new Map<string, number>();
  for (const row of data.rows) {
    if (collector && !caseNumbers.has(row.case_key)) caseNumbers.set(row.case_key, caseNumbers.size + 1);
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
      !collector || collectorChecks.has(key));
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
        {checks.map(([key, value]) => <div key={key}><code>{key}</code> {verdict(value)}</div>)}
        {missing.length > 0 && <p>{zh ? "缺少必填检查" : "Required checks missing"} {missing.join(", ")}</p>}
        <div>{zh ? "证据摘要" : "Evidence hash"}</div>
        <code style={{ whiteSpace: "normal", wordBreak: "break-all" }}>{hash ?? "—"}</code>
      </details>
    );
  }

  return (
    <>
      <dl className="evaluation-facts">
        {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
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
          <summary>{zh ? "版本" : "Variant"} {collector ? index + 1 : variant} ({rows.length})</summary>
          <div className="data-table">
            <table aria-label={collector ? `${zh ? "版本" : "Variant"} ${index + 1}` : variant}>
              <thead><tr>{headers.map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
              <tbody>
                {rows.map(row => (
                  <tr key={`${row.case_key}:${row.repetition_index}`}>
                    {[
                      collector ? caseNumbers.get(row.case_key) : row.case_key, countOrDash(row.repetition_index),
                      Object.hasOwn(statuses, row.status) ? (zh ? statuses[row.status] : row.status) : "—",
                      verdict(row.verdict), ...(reviewFacts ? [reviewLabel(row)] : []),
                      collector ? collectorReason(row.reason) : row.reason, ...milestones.map(key => ms(row.milestones?.[key])),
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
