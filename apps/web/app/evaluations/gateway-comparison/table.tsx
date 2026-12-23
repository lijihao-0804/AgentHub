import { useState, type ReactNode } from "react";

import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import {
  streamModes, type GatewayComparison, type GatewayComparisonRow as Row, type GatewayStreamMetrics,
} from "@/lib/api/gateway-comparison";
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
  const [mode, setMode] = useState("all");
  const modes = streamModes.filter(m => data.rows.some(r => r.by_mode?.some(b => b.mode === m)));
  const filtered = group === 0 && mode !== "all";
  const names = zh ? ["首正文与速度", "质量与异常", "缓存与成本", "工具调用"] :
    ["First content & speed", "Quality & errors", "Cache & cost", "Tool calls"];
  const parity = zh ? { match: "一致", mismatch: "不一致", unknown: "未知" }
    : { match: "Match", mismatch: "Mismatch", unknown: "Unknown" };
  const number = (v: number | null | undefined, suffix = "") => v != null && Number.isFinite(v) ? formatNumber(v) + suffix : missing;
  const pair = (a?: number | null, b?: number | null) =>
    a != null && b != null && Number.isFinite(a) && Number.isFinite(b)
      ? `${number(a)} / ${number(b)}` : missing;
  const absent = (total?: number | null, seen?: number | null) =>
    total != null && seen != null && Number.isInteger(total) && Number.isInteger(seen) &&
      total >= seen && seen >= 0 ? number(total - seen) : missing;
  const streamMetric = (label: string, render: (s: GatewayStreamMetrics) => ReactNode): Metric =>
    [label, row => {
      const sample = filtered ? row.by_mode?.find(b => b.mode === mode) : row;
      return sample ? render(sample) : missing;
    }];
  const amount = (v: Row["cost_per_case"], currency: string | null) =>
    v != null && v !== "" && Number.isFinite(Number(v)) ? formatCurrencyAmount(v, currency) : missing;
  const groups: Metric[][] = [
    [
      streamMetric(zh ? "首正文 P50" : "First content P50", s => <strong>{number(s.p50_ms, " ms")}</strong>),
      streamMetric(zh ? "首正文 P95" : "First content P95", s => <strong>{number(s.p95_ms, " ms")}</strong>),
      streamMetric(zh ? "流式调用" : "Stream calls", s => number(s.stream_n)),
      streamMetric(zh ? "首正文实测" : "Measured calls", s => number(s.content_n)),
      streamMetric(zh ? "首正文缺测" : "Missing content", s => absent(s.stream_n, s.content_n)),
      streamMetric(zh ? "首推理至首正文 P50 / P95（ms）" : "Reasoning to content P50 / P95 (ms)",
        s => pair(s.reasoning_to_content_p50_ms, s.reasoning_to_content_p95_ms)),
      streamMetric(zh ? "配对实测 / 首推理" : "Paired / reasoning", s => pair(s.reasoning_to_content_n, s.reasoning_n)),
      streamMetric(zh ? "首推理后缺测" : "Unpaired reasoning", s => absent(s.reasoning_n, s.reasoning_to_content_n)),
      streamMetric(zh ? "连接等待 P50 / P95（ms）" : "Connection wait P50 / P95 (ms)",
        s => pair(s.connection_wait_p50_ms, s.connection_wait_p95_ms)),
      streamMetric(zh ? "等待实测" : "Wait samples", s => number(s.connection_wait_n)),
      streamMetric(zh ? "复用 / 连接实测" : "Reused / observed", s => pair(s.connection_reused_n, s.connection_n)),
      streamMetric(zh ? "输出速度" : "Output rate", s => number(s.tokens_per_second, " token/s")),
      ...(filtered ? [streamMetric(zh ? "单档用例正确 / 已评分" : "Single-mode correct / graded",
        s => pair(s.correct, s.graded))] : []),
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
    [zh ? "变体用例总数" : "Variant cases", r => number(r.cases)],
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
      {group === 0 && modes.length > 0 && <div className={`${css.metadata} ${css.modes}`}>
        <Select value={mode} onChange={setMode} ariaLabel={zh ? "实际推理档位" : "Observed reasoning mode"}
          options={[{ value: "all", label: zh ? "全部档位" : "All modes" },
            ...modes.map(m => ({ value: m, label: m === "unknown" && zh ? "未知档位" : m }))]} />
        <span>{zh
          ? "按流式调用统计。仅配对同次调用的首推理与首正文。分档评分仅含档位明确且一致的用例。"
          : "Per stream call. Timestamps are paired within a call. Mode grades include only verified single-mode cases."}</span>
      </div>}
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
