import { useState, type ReactNode } from "react";

import { useI18n } from "@/i18n/provider";
import type { GatewayComparison, GatewayComparisonRow as Row } from "@/lib/api/gateway-comparison";
import css from "./comparison.module.css";

type Metric = [string, (row: Row) => ReactNode];
const missing = "—";

function Signature({ value }: { value: string | null }) {
  return value ? <details className={css.signature}>
    <summary>{value.slice(0, 12)}…</summary>
    <code>{value}</code>
  </details> : <>{missing}</>;
}

export default function ComparisonTable({ data }: { data: GatewayComparison }) {
  const { locale, formatNumber, formatPercent, formatCurrencyAmount } = useI18n();
  const zh = locale === "zh-CN";
  const [group, setGroup] = useState(0);
  const names = zh ? ["首正文与速度", "质量与异常", "缓存与成本", "工具调用"] :
    ["First content & speed", "Quality & errors", "Cache & cost", "Tool calls"];
  const parity = zh ? { match: "一致", mismatch: "不一致", unknown: "未知" }
    : { match: "Match", mismatch: "Mismatch", unknown: "Unknown" };
  const number = (v: number | null, suffix = "") => v != null && Number.isFinite(v) ? formatNumber(v) + suffix : missing;
  const amount = (v: Row["cost_per_case"], currency: string | null) =>
    v != null && v !== "" && Number.isFinite(Number(v)) ? formatCurrencyAmount(v, currency) : missing;
  const groups: Metric[][] = [
    [
      [zh ? "首正文 P50" : "First content P50", r => <strong>{number(r.p50_ms, " ms")}</strong>],
      [zh ? "首正文 P95" : "First content P95", r => <strong>{number(r.p95_ms, " ms")}</strong>],
      [zh ? "首正文实测" : "Measured cases", r => number(r.content_n)],
      [zh ? "首正文缺测" : "Missing samples", r => r.cases != null && r.content_n != null && r.cases >= r.content_n
        ? number(r.cases - r.content_n) : missing],
      [zh ? "输出速度" : "Output rate", r => number(r.tokens_per_second, " token/s")],
    ],
    [
      [zh ? "已评分" : "Graded", r => number(r.graded)],
      [zh ? "正确" : "Correct", r => number(r.correct)],
      [zh ? "失败" : "Failures", r => number(r.failures)],
      [zh ? "超时" : "Timeouts", r => number(r.timeouts)],
      [zh ? "截断" : "Truncated", r => number(r.truncated)],
      [zh ? "协议错误" : "Protocol errors", r => number(r.protocol_errors)],
    ],
    [
      [zh ? "缓存命中率" : "Cache hit ratio", r => r.cache_ratio != null && r.cache_ratio >= 0 && r.cache_ratio <= 1
        ? formatPercent(r.cache_ratio) : missing],
      [zh ? "单例成本" : "Cost per case", r => amount(r.cost_per_case, r.currency)],
      [zh ? "缓存节省" : "Cache savings", r => amount(r.cache_savings, r.currency)],
    ],
    [
      [zh ? "工具用例" : "Tool cases", r => number(r.tool_cases)],
      [zh ? "参数正确" : "Valid arguments", r => number(r.tool_args_ok)],
      [zh ? "调用成功" : "Successful calls", r => number(r.tool_success)],
    ],
  ];
  const metrics: Metric[] = [
    [zh ? "用例总数" : "Cases", r => number(r.cases)],
    ...groups[group],
    [zh ? "生产一致性" : "Production parity", r => <span className={css.parity} data-state={r.parity}>{parity[r.parity]}</span>],
    [zh ? "配置签名" : "Signature", r => <Signature value={r.signature} />],
  ];
  return (
    <section className={css.report} aria-label={zh ? "变体对照" : "Variant comparison"}>
      <div className={css.groups}>
        {names.map((name, i) => <button type="button" key={i} aria-pressed={group === i}
          onClick={() => setGroup(i)}>{name}</button>)}
      </div>
      <div className={css.metadata}>
        <span>{zh ? `${data.rows.length} 个变体 · — 表示无证据` : `${data.rows.length} variants · — means no evidence`}</span>
        <div>{zh ? "生产签名" : "Production signature"} <Signature value={data.production_signature} /></div>
      </div>
      {data.rows.length > 2 && <small className={css.hint}>
        {zh ? "左右滑动查看其他变体" : "Swipe to compare more variants"}
      </small>}
      <div className={css.scroll} tabIndex={0} role="region" aria-label={names[group]}>
        <table aria-label={names[group]}>
          <thead><tr>
            <th scope="col">{zh ? "模型与变体" : "Model & variant"}</th>
            {data.rows.map(row => (
              <th key={row.run_id + row.variant_id} scope="col">
                <span>{row.model ?? missing}</span>
                <small>{row.adapter ?? missing} · {row.mode === "mixed" && zh ? "混合" : row.mode ?? missing}</small>
                <small title={`${row.run_id} / ${row.variant_id}`}>{row.run_id.slice(0, 8)} / {row.variant_id.slice(0, 8)}</small>
              </th>
            ))}
          </tr></thead>
          <tbody>{metrics.map(([label, render]) => (
            <tr key={label}>
              <th scope="row">{label}</th>
              {data.rows.map(row => <td key={row.run_id + row.variant_id}>{render(row)}</td>)}
            </tr>
          ))}</tbody>
        </table>
      </div>
    </section>
  );
}
