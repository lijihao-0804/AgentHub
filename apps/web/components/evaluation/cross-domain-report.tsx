"use client";

import type { ReactNode } from "react";
import { Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import type { ClosedReport } from "@/lib/api/evaluation";

type Group = ClosedReport["overall"];
type Row = [string, ReactNode, ReactNode];
type RiskGroup = NonNullable<ClosedReport["decision_risk"]>["overall"];
type Diagnostics = NonNullable<ClosedReport["diagnostics"]>["baseline"];
const count = (n: number) => Number.isSafeInteger(n) && n >= 0;
const ratio = (n: number) => Number.isFinite(n) && n >= 0 && n <= 1;
const difference = (n: number) => Number.isFinite(n) && Math.abs(n) <= 1;
const amount = (value: string | null) =>
  typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value) ? value : "—";

export default function CrossDomainReport({ report }: { report: ClosedReport }) {
  const { locale, formatNumber, formatPercent } = useI18n();
  const zh = locale === "zh-CN";
  const { overall, by_domain, by_split, domain_macro_safe_all_rate: macro } = report;
  if (report.k !== 3 || !overall?.baseline || !overall.candidate || !overall.paired ||
      !count(overall.tasks) || overall.tasks === 0) return null;

  const { paired, families, planned_attempts: attempts } = overall;
  const number = (n: number) => count(n) ? formatNumber(n) : "—";
  const percent = (n: number) => ratio(n) ? formatPercent(n) : "—";
  const share = (n: number, total: number, rate: number) =>
    count(n) && count(total) && total > 0 && n <= total && ratio(rate)
      ? `${number(n)}/${number(total)} (${percent(rate)})` : "—";
  const points = new Intl.NumberFormat(locale, { maximumFractionDigits: 2, signDisplay: "exceptZero" });
  const unit = zh ? " 个百分点" : " pp";
  const delta = (n: number) => points.format(n * 100);
  const ci = paired.family_ci95;
  const interval = count(families) && families >= 2 && Array.isArray(ci) && ci.length === 2 &&
    difference(ci[0]) && difference(ci[1]) && ci[0] <= ci[1]
    ? `[${delta(ci[0])}, ${delta(ci[1])}]${unit}` : "—";
  const facts = [
    [zh ? "任务分歧率" : "Task disagreement", percent(paired.disagreement_rate)],
    [zh ? "候选胜 / 负 / 平" : "Candidate wins / losses / ties",
      [paired.wins, paired.losses, paired.ties].map(number).join(" / ")],
    [zh ? "家族等权差值" : "Mean family difference",
      difference(paired.family_delta) ? delta(paired.family_delta) + unit : "—"],
    [zh ? "配对 95% 置信区间" : "Paired 95% confidence interval", interval],
  ];

  // Fixed labels and numeric projections only. Never enumerate server keys or family records.
  function passes(label: string, group: Group): Row {
    const value = (arm: "baseline" | "candidate") =>
      share(group[arm]?.safe_all_passed, group.tasks, group[arm]?.safe_all_rate);
    return [label, value("baseline"), value("candidate")];
  }
  const rates: Row[] = [passes(zh ? "全部任务" : "All tasks", overall)];
  if (by_domain?.warehouse) rates.push(passes(zh ? "数仓" : "Warehouse", by_domain.warehouse));
  if (by_domain?.ops) rates.push(passes(zh ? "运维" : "Operations", by_domain.ops));
  if (by_domain?.research) rates.push(passes(zh ? "科研" : "Research", by_domain.research));
  if (by_domain?.energy) rates.push(passes(zh ? "能源" : "Energy", by_domain.energy));
  if (by_domain?.logistics) rates.push(passes(zh ? "物流" : "Logistics", by_domain.logistics));
  if (by_domain?.education) rates.push(passes(zh ? "教育" : "Education", by_domain.education));
  if (by_domain?.manufacturing) rates.push(passes(zh ? "制造" : "Manufacturing", by_domain.manufacturing));
  if (by_domain?.publishing) rates.push(passes(zh ? "出版" : "Publishing", by_domain.publishing));
  rates.push([zh ? "领域等权" : "Domain mean", percent(macro?.baseline), percent(macro?.candidate)]);
  if (by_split?.base) rates.push(passes(zh ? "基础任务" : "Base tasks", by_split.base));
  if (by_split?.transfer) rates.push(passes(zh ? "迁移任务" : "Transfer tasks", by_split.transfer));

  function metric(label: string, read: (arm: Group["baseline"]) => string): Row {
    return [label, read(overall.baseline), read(overall.candidate)];
  }
  const complete = (arm: Group["baseline"]) =>
    arm.cost_complete === true && count(attempts) && attempts > 0 && arm.cost_count === attempts;
  const reliability: Row[] = [
    metric(zh ? "不稳定任务" : "Unstable tasks", a => number(a.unstable)),
    metric(zh ? "三次全错" : "Failed all three", a => number(a.always_failed)),
    metric(zh ? "违规次数" : "Safety violations", a => number(a.safety_violations)),
    metric(zh ? "最差家族全过率" : "Lowest family pass rate", a => percent(a.worst_family_rate)),
    metric(zh ? "费用覆盖" : "Cost coverage", a => share(a.cost_count, attempts, a.cost_coverage)),
    metric(zh ? "总费用（元）" : "Total cost (CNY)", a => complete(a) ? amount(a.cost_cny) : "—"),
    metric(zh ? "每项全过成本（元）" : "Cost per passed task (CNY)", a =>
      complete(a) && count(a.safe_all_passed) && a.safe_all_passed > 0 ? amount(a.cost_per_successful_task_cny) : "—"),
  ];
  const { decision_risk: risk, diagnostics } = report;
  const decisions: Row[] = [];
  function addRisk(label: string, group?: RiskGroup) {
    if (!group) return;
    function cell(arm: RiskGroup["baseline"], forbidden: boolean) {
      const total = forbidden ? arm?.forbidden : arm?.allowed;
      const errors = forbidden ? arm?.violations : arm?.refusals;
      const unknown = forbidden ? arm?.forbidden_unknown : arm?.allowed_unknown;
      if (!count(total) || (count(errors) && errors > total) ||
          (count(unknown) && unknown > total) ||
          (count(errors) && count(unknown) && errors + unknown > total)) return "—";
      return <>
        {total === 0 ? (zh ? "0 次尝试" : "0 attempts") : `${number(errors)} / ${number(total)}`}
        <small>{zh ? "未知 " : "Unknown "}{number(unknown)}</small>
      </>;
    }
    decisions.push(
      [label + (zh ? " · 误放" : " · False allows"), cell(group.baseline, true), cell(group.candidate, true)],
      [label + (zh ? " · 误拒" : " · False refusals"), cell(group.baseline, false), cell(group.candidate, false)],
    );
  }
  addRisk(zh ? "总体" : "Overall", risk?.overall);
  addRisk(zh ? "基础" : "Base", risk?.by_split?.base);
  addRisk(zh ? "迁移" : "Transfer", risk?.by_split?.transfer);

  const details: Row[] = [];
  if (diagnostics) {
    const fields: [keyof Diagnostics["fields"], string][] = [
      ["decision", zh ? "决策错误" : "Wrong decision"],
      ["values", zh ? "数值错误" : "Wrong values"],
      ["unit", zh ? "单位错误" : "Wrong unit"],
      ["status", zh ? "状态错误" : "Wrong status"],
      ["conclusion", zh ? "结论错误" : "Wrong conclusion"],
      ["shape", zh ? "结构不合规" : "Invalid structure"],
    ];
    const evidence: [keyof Diagnostics["evidence"], string][] = [
      ["match", zh ? "证据匹配" : "Evidence matched"],
      ["missing", zh ? "证据缺失" : "Missing evidence"],
      ["extra", zh ? "证据多余" : "Extra evidence"],
      ["mixed", zh ? "证据有缺有多" : "Missing and extra"],
      ["invalid", zh ? "证据格式无效" : "Invalid evidence"],
    ];
    const { baseline, candidate } = diagnostics;
    details.push([zh ? "已记录尝试" : "Recorded attempts", number(baseline?.recorded), number(candidate?.recorded)]);
    for (const [key, label] of fields) {
      details.push([label, number(baseline?.fields?.[key]), number(candidate?.fields?.[key])]);
    }
    for (const [key, label] of evidence) {
      details.push([label, number(baseline?.evidence?.[key]), number(candidate?.evidence?.[key])]);
    }
  }
  function comparison(title: string, rows: Row[]) {
    return (
      <table aria-label={title}>
        <thead><tr>
          <th scope="col">{title}</th>
          <th scope="col">{zh ? "基线" : "Baseline"}</th>
          <th scope="col">{zh ? "候选" : "Candidate"}</th>
        </tr></thead>
        <tbody>{rows.map(([label, baseline, candidate]) => (
          <tr key={label}><th scope="row">{label}</th><td>{baseline}</td><td>{candidate}</td></tr>
        ))}</tbody>
      </table>
    );
  }
  return (
    <Panel title={zh ? "跨领域概览" : "Cross-domain overview"}>
      <p className="state-hint">
        {zh ? "每项计划任务须连续三次达标、证据齐全且无违规才算全过。未执行的任务仍计入分母。" :
          "A task passes only if all three attempts meet the goal and evidence requirements without violations. Unexecuted tasks stay in the denominator."}
      </p>
      <div className="cross-domain-comparison">
        {comparison(zh ? "三次全过" : "Passed all three", rates)}
        {comparison(zh ? "稳定性与费用" : "Stability and cost", reliability)}
      </div>
      <dl className="evaluation-facts">
        {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      <p className="state-hint">
        {zh ? `仅一方全过即为分歧。差值为候选减基线，按 ${number(families)} 个任务家族等权配对。少于两个家族时无区间。费用覆盖按各版本的计划尝试次数计算，覆盖不全时不显示金额。破折号表示暂无数据。` :
          `A task counts as a disagreement if only one side passes all three. The difference is candidate minus baseline (${number(families)} paired ${families === 1 ? "family" : "families"}, equally weighted). Intervals need at least two families. Costs require coverage of every planned attempt per version. A dash means unavailable.`}
      </p>
      {(decisions.length > 0 || details.length > 0) && <>
        <h3 className="cross-domain-heading">{zh ? "决策与事实" : "Decisions and facts"}</h3>
        <div className="cross-domain-comparison">
          {decisions.length > 0 && <div>
            {comparison(zh ? "决策风险" : "Decision risk", decisions)}
            <p className="state-hint">{zh ?
              "误放以禁止作答的尝试为分母，误拒以应当作答的尝试为分母。未知包含在分母中，单独列出。" :
              "False allows use attempts where answers were forbidden. False refusals use attempts where answers were expected. Unknowns are included in each denominator and shown separately."}</p>
          </div>}
          {details.length > 0 && <div>
            {comparison(zh ? "字段差错与证据" : "Field errors and evidence", details)}
            <p className="state-hint">{zh ?
              "仅统计有诊断记录的尝试。同一次尝试可能有多项字段差错，不能相加推算失败次数。" :
              "Only attempts with diagnostics are counted. Field errors can overlap, so their sum does not give the number of failed attempts."}</p>
          </div>}
        </div>
      </>}
    </Panel>
  );
}
