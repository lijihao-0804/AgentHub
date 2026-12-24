"use client";

import { Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import type { ClosedReport } from "@/lib/api/evaluation";

type Group = ClosedReport["overall"];
type Row = [string, string, string];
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
    </Panel>
  );
}
