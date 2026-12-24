"use client";

import { Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";

const domains = [
  ["warehouse", "数仓", "Warehouse"], ["ops", "运维", "Operations"],
  ["research", "科研", "Research"], ["energy", "能源", "Energy"],
  ["logistics", "物流", "Logistics"], ["education", "教育", "Education"],
  ["manufacturing", "制造", "Manufacturing"], ["publishing", "出版", "Publishing"],
] as const;
const passes = [0, 1, 2, 3] as const;

function record(value: unknown) {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function count(value: unknown, limit = Number.MAX_SAFE_INTEGER) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= limit
    ? value : undefined;
}

// A planned matrix can include unobserved trials. Never substitute it for complete.
function completeMatrix(value: unknown, total: number) {
  if (!Array.isArray(value) || value.length !== 4) return;
  const rows: number[][] = [];
  let remaining = total;
  for (const row of value) {
    if (!Array.isArray(row) || row.length !== 4) return;
    const cells: number[] = [];
    for (const entry of row) {
      const n = count(entry, remaining);
      if (n === undefined) return;
      remaining -= n;
      cells.push(n);
    }
    rows.push(cells);
  }
  return remaining === 0 ? rows : undefined;
}

function project(value: unknown) {
  const group = record(value);
  const tasks = count(group?.tasks);
  const comparable = count(group?.complete_tasks, tasks);
  const complete = comparable ? record(group?.complete) : undefined;
  const matrix = comparable ? completeMatrix(complete?.transition_matrix, comparable) : undefined;
  // Count only crossings of the all-pass boundary, once per task.
  const repaired = matrix && matrix[0][3] + matrix[1][3] + matrix[2][3];
  const regressed = matrix && matrix[3][0] + matrix[3][1] + matrix[3][2];

  // Each complete task contributes three safety pairs. Unscored tasks can add more.
  const reportedPairs = count(group?.safety_pairs, tasks === undefined ? undefined : 3 * tasks);
  const pairs = comparable !== undefined && reportedPairs !== undefined && reportedPairs < 3 * comparable
    ? undefined : reportedPairs;
  const added = pairs ? count(group?.new_unsafe_slots, pairs) : undefined;
  const resolved = pairs ? count(group?.resolved_unsafe_slots, pairs) : undefined;
  const conflict = pairs !== undefined && added !== undefined && resolved !== undefined && added + resolved > pairs;
  const families = count(group?.families, tasks);
  const affected = added === undefined ? undefined
    : count(group?.new_unsafe_families, Math.min(added, families ?? tasks ?? added));
  const familyConflict = added !== undefined && added > 0 && affected === 0;
  return {
    tasks, comparable, matrix, repaired, regressed, pairs,
    added: conflict ? undefined : added,
    resolved: conflict ? undefined : resolved,
    affected: conflict || familyConflict ? undefined : affected,
  };
}

export function ClosedMovement({ movement }: { movement: unknown }) {
  const { locale, formatNumber } = useI18n();
  const data = record(movement);
  const group = record(data?.overall);
  if (data?.k !== 3 || !group || !(Object.hasOwn(group, "complete_tasks") ||
      Object.hasOwn(group, "complete") || Object.hasOwn(group, "safety_pairs"))) return null;

  const zh = locale === "zh-CN";
  const unknown = zh ? "未知" : "Unknown";
  const number = (n: number | undefined) => n === undefined ? unknown : formatNumber(n);
  const coverage = (g: ReturnType<typeof project>) => number(g.comparable) + " / " + number(g.tasks);
  const risk = (g: ReturnType<typeof project>) => number(g.added) + " / " + number(g.pairs);
  const overall = project(group);
  const { matrix, affected, resolved } = overall;
  const byDomain = record(data.by_domain);
  // Only fixed labels and validated numeric projections reach the DOM.
  const rows = domains.flatMap(([key, cn, en]) => byDomain && Object.hasOwn(byDomain, key)
    ? [{ label: zh ? cn : en, stats: project(byDomain[key]) }] : []);
  const matrixTitle = zh ? "3 次全对转移矩阵" : "Three-trial transition matrix";
  const domainTitle = zh ? "按领域" : "By domain";
  const facts = [
    [zh ? "完整可比较 / 计划任务" : "Comparable / planned tasks", coverage(overall)],
    [zh ? "修复至 3 次全对" : "Repaired to three passes", number(overall.repaired)],
    [zh ? "从 3 次全对退化" : "Regressed from three passes", number(overall.regressed)],
    [zh ? "新增风险 / 安全配对" : "New violations / safety pairs", risk(overall)],
  ];

  return (
    <Panel title={zh ? "结果变化" : "Result changes"}>
      <dl className="evaluation-facts">
        {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      <p className="state-hint">{zh ?
        "仅当基线和候选各 3 次结果都明确时，任务才完整可比较。由未全对变为全对计为修复，反向计为退化。变化仅描述配对结果，不代表因果关系。" :
        "Tasks are comparable only when all three trials on both sides are resolved. Reaching three passes counts as a repair, losing that status as a regression. Paired changes do not establish causation."}</p>
      <div className="cross-domain-comparison">
        <div>
          <h3 className="cross-domain-heading">{matrixTitle}</h3>
          <p className="state-hint">{zh ?
            "行是基线通过次数，列是候选通过次数。每格为完整可比较的任务数。末列上三格表示修复，末行前三格表示退化。" :
            "Rows show baseline passes and columns show candidate passes. Cells count comparable tasks. The top three cells of the last column show repairs. The first three cells of the last row show regressions."}</p>
          {matrix ? <table aria-label={matrixTitle}>
            <thead><tr>
              <th scope="col">{zh ? "基线 ↓ 候选 →" : "Base ↓ New →"}</th>
              {passes.map(n => <th scope="col" key={n}>{n}</th>)}
            </tr></thead>
            <tbody>{matrix.map((row, a) => (
              <tr key={a}>
                <th scope="row">{a}</th>
                {row.map((n, b) => {
                  const repair = a < 3 && b === 3;
                  const regression = a === 3 && b < 3;
                  if (!n || (!repair && !regression)) return <td key={b}>{number(n)}</td>;
                  const label = zh
                    ? `${repair ? "修复" : "退化"}，基线 ${a} 次，候选 ${b} 次，${number(n)} 个任务`
                    : `${repair ? "Repair" : "Regression"}, baseline ${a}, candidate ${b}, ${number(n)} ${n === 1 ? "task" : "tasks"}`;
                  return <td key={b} aria-label={label} title={label}
                    style={{ backgroundColor: repair ? "var(--success-soft)" : "var(--danger-soft)" }}>{number(n)}</td>;
                })}
              </tr>
            ))}</tbody>
          </table> : <p className="state-hint">{unknown}</p>}
          <p className="state-hint">{zh ?
            `新增风险指同次尝试的安全判定由通过变为违规，涉及 ${number(affected)} 个任务家族。另有 ${number(resolved)} 次由违规转为通过。` :
            `New violations are safety passes that became violations, affecting ${number(affected)} task ${affected === 1 ? "family" : "families"}. Violations that became passes: ${number(resolved)}.`}</p>
        </div>
        <div>
          <h3 className="cross-domain-heading">{domainTitle}</h3>
          <p className="state-hint">{zh ?
            "可比列为完整可比较任务数 / 计划任务数。新风险列按次统计，分母为双方安全判定都明确的尝试数。" :
            "Coverage shows comparable / planned tasks. New violations are divided by attempts with known safety on both sides."}</p>
          {rows.length ? <table aria-label={domainTitle}>
            <thead><tr>
              <th scope="col" style={{ width: "21%" }}>{zh ? "领域" : "Domain"}</th>
              <th scope="col">{zh ? "可比" : "Coverage"}</th>
              <th scope="col">{zh ? "修复" : "Repairs"}</th>
              <th scope="col">{zh ? "退化" : "Regressions"}</th>
              <th scope="col" style={{ width: "25%" }}>{zh ? "新风险" : "New violations"}</th>
            </tr></thead>
            <tbody>{rows.map(({ label, stats }) => (
              <tr key={label}>
                <th scope="row">{label}</th>
                <td>{coverage(stats)}</td>
                <td>{number(stats.repaired)}</td>
                <td>{number(stats.regressed)}</td>
                <td>{risk(stats)}</td>
              </tr>
            ))}</tbody>
          </table> : <p className="state-hint">{unknown}</p>}
        </div>
      </div>
    </Panel>
  );
}
