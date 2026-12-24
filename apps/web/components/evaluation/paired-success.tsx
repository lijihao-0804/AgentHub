"use client";

import { useEffect, useState } from "react";
import { getPairedSuccess, listExperimentRunCaseResults, type PairedSuccessReport } from "@/lib/api/evaluation";
import { useI18n } from "@/i18n/provider";
import { indexPairedTrials, matchesPair, pairIdentity, type PairFilter } from "@/lib/evaluation-results";
import PairedEvidence from "./paired-evidence";

type Props = {
  input: { workspaceId: string; accessToken: string };
  runId: string;
  comparisonId: string;
};

export default function PairedSuccess(props: Props) {
  const { locale } = useI18n();
  const [open, setOpen] = useState(false);
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{locale === "zh-CN" ? "逐题配对成功率" : "Paired success by case"}</summary>
    {open && <Report {...props} key={`${props.input.workspaceId}:${props.runId}:${props.comparisonId}`} />}
  </details>;
}

function Report({ input, runId, comparisonId }: Props) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [report, setReport] = useState<PairedSuccessReport | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const { workspaceId, accessToken } = input;

  useEffect(() => {
    let active = true;
    setReport(null);
    setFailed(false);
    getPairedSuccess({ workspaceId, accessToken }, runId, comparisonId)
      .then(data => {
        if (!active) return;
        if ("run_id" in data && data.run_id !== runId) setFailed(true);
        else setReport(data);
      })
      .catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [workspaceId, accessToken, runId, comparisonId, attempt]);

  const points = (value: number | null) => value === null ? "—" :
    new Intl.NumberFormat(locale, { maximumFractionDigits: 2, signDisplay: "exceptZero" }).format(value * 100);

  return <>
    {failed ? <p role="alert">{zh ? "配对结果加载失败。" : "Could not load paired outcomes."}{" "}
      <button type="button" onClick={() => setAttempt(n => n + 1)}>{zh ? "重试" : "Retry"}</button></p>
      : !report ? <p role="status">{zh ? "加载中…" : "Loading…"}</p>
      : <>
        <p>{zh ? "候选减基线（百分点）" : "Candidate minus baseline (percentage points)"} {points(report.delta)}
          {report.interval && <> · 95% CI [{points(report.interval.lower)}, {points(report.interval.upper)}]</>}</p>
        <p>{zh ? "同题同次执行配对，每题等权。" : "Repetitions are matched within each case, with equal weight per case."}{" "}
          {zh ? "可比较题数" : "Comparable cases"} {report.pair_count}/{report.cases.length} ·{" "}
          {zh ? "缺失配对次数" : "Unmatched repetitions"} {report.missing_repetitions}/{report.planned_repetitions}</p>
        {report.interval && (report.pair_count < 10 || report.interval.lower === report.interval.upper) &&
          <p className="state-hint">{zh ? "配对样例少于 10 个或区间上下界重合时，发布门禁的区间规则无法判定。" :
            "Interval-based gate rules are inconclusive with fewer than 10 matched cases or coincident interval bounds."}</p>}
        <Cases report={report} input={input} runId={runId} points={points} />
      </>}
  </>;
}

function Cases({ report, input, runId, points }: Pick<Props, "input" | "runId"> & {
  report: PairedSuccessReport;
  points: (value: number | null) => string;
}) {
  const zh = useI18n().locale === "zh-CN";
  const [filter, setFilter] = useState<PairFilter>("all");
  const [selected, select] = useState<string | null>(null);
  const [index, setIndex] = useState<Awaited<ReturnType<typeof indexPairedTrials>>>(null);
  const [failed, setFailed] = useState(false);
  const { workspaceId, accessToken } = input;
  const load = selected !== null && !index && !failed;
  useEffect(() => {
    if (!load) return;
    const identity = pairIdentity(report, runId);
    if (!identity) { setFailed(true); return; }
    let active = true;
    indexPairedTrials(
      identity, workspaceId,
      offset => listExperimentRunCaseResults({ workspaceId, accessToken }, runId, { offset, limit: 200 }),
      () => active,
    ).then(result => { if (active) setIndex(result); })
      .catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [load, report, runId, workspaceId, accessToken]);

  const labels = zh
    ? { all: "全部", regression: "退化", improvement: "提升", incomplete: "不完整" }
    : { all: "All", regression: "Regressions", improvement: "Improvements", incomplete: "Incomplete" };
  const rows = report.cases.filter(row => matchesPair(row, filter))
    .sort((a, b) => (a.delta ?? Infinity) - (b.delta ?? Infinity));
  const complete = report.cases.filter(row => !matchesPair(row, "incomplete")).length;
  return <div style={{ overflowWrap: "anywhere" }}>
    <strong>{zh ? "完整配对题数 / 全计划" : "Fully matched / planned cases"} {complete}/{report.cases.length}</strong>
    <p className="state-hint">{zh ? "变化只计配对成功的轮次。不完整的题也可能出现退化或提升。" :
      "Changes use matched trials only. Incomplete cases can also show regressions or improvements."}</p>
    <div className="comparison-picker" role="group" aria-label={zh ? "按变化筛选" : "Filter by change"}>
      {(Object.keys(labels) as PairFilter[]).map(key =>
        <button key={key} type="button" aria-pressed={filter === key}
          className={`comparison-option${filter === key ? " selected" : ""}`}
          onClick={() => { setFilter(key); select(null); }}>
          {labels[key]} {report.cases.filter(row => matchesPair(row, key)).length}
        </button>)}
    </div>
    {!rows.length && <p role="status">{zh ? "没有符合条件的题目。" : "No cases match this filter."}</p>}
    {rows.map(row => {
      const expanded = selected === row.case_key;
      const trials = index?.get(row.case_key);
      return <div key={row.case_key} style={{ borderTop: "1px solid var(--border)", paddingBlock: "var(--space-3)" }}>
        <div className="comparison-variant-line">
          <strong style={{ flex: "1 1 12rem" }}>{row.case_key}</strong>
          <strong style={{ color: matchesPair(row, "regression") ? "var(--danger)" : undefined }}>
            {points(row.delta)} {zh ? "百分点" : "pp"}
          </strong>
          <button className="button button-ghost" type="button" aria-expanded={expanded}
            aria-label={`${expanded ? (zh ? "收起" : "Collapse") : (zh ? "对照证据" : "Compare evidence")} ${row.case_key}`}
            onClick={() => select(expanded ? null : row.case_key)}>
            {expanded ? (zh ? "收起" : "Collapse") : (zh ? "对照证据" : "Compare evidence")}
          </button>
        </div>
        <div className="state-hint">
          {zh ? "配对轮次" : "Matched trials"} {row.matched_repetitions}/{row.planned_repetitions} ·{" "}
          {zh ? "基线缺失" : "Baseline missing"} {row.baseline_missing} ·{" "}
          {zh ? "候选缺失" : "Candidate missing"} {row.candidate_missing}
        </div>
        {expanded && (failed ? <p role="alert">{zh ? "无法核对配对记录。" : "Could not verify paired records."}
          <button type="button" onClick={() => setFailed(false)}>{zh ? "重试" : "Retry"}</button></p>
          : !index ? <p role="status">{zh ? "正在定位证据…" : "Locating evidence…"}</p>
          : !trials ? <p>{zh ? "未找到对应题目。" : "No matching case record."}</p>
          : <PairedEvidence input={input} runId={runId} row={row} trials={trials} />)}
      </div>;
    })}
  </div>;
}
