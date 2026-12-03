"use client";

import { useI18n } from "@/i18n/provider";
import type { AnalysisQueryResultContent } from "@/lib/api/artifacts";

type MetricRow = {
  scope: string;
  start: string;
  end: string;
  numerator: number | null;
  denominator: number | null;
  rate: number | null;
  changePp: number | null;
};

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** True when this artifact is a warehouse registration-conversion metric result. */
export function isMetricEvidence(query: AnalysisQueryResultContent): boolean {
  return (
    query.metric_arguments !== undefined &&
    query.columns.includes("signups") &&
    query.columns.includes("views")
  );
}

/**
 * Structured analytics evidence card for the registration-conversion metric.
 *
 * Renders the tool's own numbers — numerator (signups), denominator (views),
 * conversion rate, and percentage-point delta — per scope/window, straight from
 * the persisted artifact (never from the model's prose). A zero denominator has
 * no rate or comparable change, so it is shown as "not comparable / N/A" rather
 * than 0%. Truncated evidence stays fully readable because the card is built
 * from the stored rows, independent of the model's final text.
 */
export default function MetricEvidenceCard({ query }: { query: AnalysisQueryResultContent }) {
  const { locale, formatNumber } = useI18n();
  const isZh = locale === "zh-CN";
  const cols = query.columns;
  const at = (name: string) => cols.indexOf(name);
  const [iScope, iStart, iEnd, iN, iD, iRate, iPP] = [
    at("scope"),
    at("start_date"),
    at("end_date"),
    at("signups"),
    at("views"),
    at("rate_pct"),
    at("change_pp"),
  ];
  const rows: MetricRow[] = query.rows.map((row) => ({
    scope: iScope >= 0 ? String(row[iScope] ?? "") : "",
    start: iStart >= 0 ? String(row[iStart] ?? "") : "",
    end: iEnd >= 0 ? String(row[iEnd] ?? "") : "",
    numerator: iN >= 0 ? asNumber(row[iN]) : null,
    denominator: iD >= 0 ? asNumber(row[iD]) : null,
    rate: iRate >= 0 ? asNumber(row[iRate]) : null,
    changePp: iPP >= 0 ? asNumber(row[iPP]) : null,
  }));

  const total = query.row_count ?? rows.length;
  const shown = rows.slice(0, 60);

  const rateText = (v: number | null) => (v === null ? (isZh ? "不可比" : "N/A") : `${v.toFixed(2)}%`);
  const ppText = (v: number | null) =>
    v === null ? (isZh ? "不可比" : "N/A") : `${v > 0 ? "+" : ""}${v.toFixed(2)}pp`;

  return (
    <div className="metric-evidence">
      {query.truncated && (
        <p className="state-hint">
          {isZh
            ? `结果被截断：仅展示 ${formatNumber(shown.length)} / ${formatNumber(total)} 行；完整取数请以独立 SQL 复核。`
            : `Truncated: showing ${formatNumber(shown.length)} of ${formatNumber(total)} rows; verify against independent SQL.`}
        </p>
      )}
      <div className="metric-card-grid">
        {shown.map((row, i) => (
          <div className="metric-card" key={`${row.scope}:${row.start}:${i}`}>
            <p className="artifact-card-meta">
              <strong>{row.scope}</strong>
              {row.start ? ` · ${row.start}~${row.end}` : ""}
            </p>
            <dl className="metric-values">
              <div>
                <dt>{isZh ? "分子(注册)" : "Numerator"}</dt>
                <dd>{row.numerator === null ? "—" : formatNumber(row.numerator)}</dd>
              </div>
              <div>
                <dt>{isZh ? "分母(曝光)" : "Denominator"}</dt>
                <dd>{row.denominator === null ? "—" : formatNumber(row.denominator)}</dd>
              </div>
              <div>
                <dt>{isZh ? "转化率" : "Rate"}</dt>
                <dd>{rateText(row.rate)}</dd>
              </div>
              <div>
                <dt>{isZh ? "百分点差" : "Δ pp"}</dt>
                <dd>{ppText(row.changePp)}</dd>
              </div>
            </dl>
          </div>
        ))}
      </div>
      {rows.length > shown.length && (
        <p className="state-hint">
          {isZh
            ? `共 ${formatNumber(rows.length)} 行，仅展示前 ${formatNumber(shown.length)} 行。`
            : `Showing first ${formatNumber(shown.length)} of ${formatNumber(rows.length)} rows.`}
        </p>
      )}
    </div>
  );
}
