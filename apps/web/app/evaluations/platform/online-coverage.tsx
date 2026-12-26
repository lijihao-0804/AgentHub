"use client";

import { useEffect, useRef, useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import { apiRequest, isRecord } from "@/lib/api/client";
import type { OnlinePolicySummary } from "@/lib/api/evaluation";

import styles from "./online-coverage.module.css";

const channels = ["ordinary", "coach", "voice", "ui"] as const;
const metrics = ["eligible", "sampled", "dispatched", "judgeable", "lost", "failed"] as const;
type Counts = Record<typeof metrics[number], number | null>;
type Coverage = Record<typeof channels[number], Counts | null> & {
  window_start: string;
  window_end: string;
};

function valid(value: unknown, policy: string): value is Coverage {
  if (!isRecord(value) || typeof value.window_start !== "string" || typeof value.window_end !== "string"
    || !(Date.parse(value.window_start) < Date.parse(value.window_end))) return false;
  return channels.every(channel => {
    const row = value[channel];
    if (channel === "ordinary" && !policy) return row === null;
    return isRecord(row) && metrics.every(metric => {
      const count = row[metric];
      return count === null || (typeof count === "number" && Number.isSafeInteger(count) && count >= 0);
    });
  });
}

export default function OnlineCoverage({ policies }: { policies: OnlinePolicySummary[] }) {
  const { workspaceId, accessToken } = useFrontendSession();
  const { locale, formatDateTime } = useI18n();
  const zh = locale === "zh-CN";
  const [policy, setPolicy] = useState("");
  const [result, setResult] = useState<Coverage | "loading" | "error" | null>(null);
  const pending = useRef<AbortController | null>(null);
  // The page remounts this panel on session, access and policy-list changes.
  useEffect(() => () => pending.current?.abort(), []);

  function changePolicy(next: string) {
    if (next === policy) return;
    pending.current?.abort();
    pending.current = null;
    setPolicy(next);
    setResult(null);
  }

  async function load() {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setResult("loading");
    const query = new URLSearchParams({ hours: "24" });
    if (policy) query.set("policy_id", policy);
    try {
      const data = await apiRequest<unknown>(
        `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/evaluation/online-coverage?${query}`,
        accessToken, { signal: controller.signal },
      );
      if (!controller.signal.aborted) setResult(valid(data, policy) ? data : "error");
    } catch {
      if (!controller.signal.aborted) setResult("error");
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }

  const title = zh ? "近 24 小时采样对账" : "Sampling coverage · Last 24 hours";
  const labels = zh ? ["普通运行", "教练", "语音", "交互卡片"] : ["Ordinary runs", "Coach", "Voice", "UI cards"];
  const headings = zh ? ["合格", "采样", "派发", "可判", "失联", "失败"]
    : ["Eligible", "Sampled", "Dispatched", "Judgeable", "Lost", "Failed"];
  const busy = result === "loading";
  return (
    <section className={styles.coverage} aria-label={title}>
      <div className={styles.controls}>
        <h3>{title}</h3>
        <Select
          ariaLabel={zh ? "在线采样策略" : "Online sampling policy"}
          value={policy}
          onChange={changePolicy}
          options={[
            { value: "", label: zh ? "无策略" : "No policy" },
            ...policies.filter(p => p.status === "PUBLISHED").map(p => ({ value: p.id, label: p.name })),
          ]}
        />
        <button type="button" className="button button-ghost button-sm" disabled={busy} onClick={load}>
          {busy ? (zh ? "查询中…" : "Loading…") : result === "error" ? (zh ? "重试" : "Retry")
            : result ? (zh ? "刷新" : "Refresh") : (zh ? "查询" : "Load coverage")}
        </button>
      </div>
      {result === "error" && <p role="alert">{zh ? "查询失败，请检查访问权限后重试。" : "Check your access and try again."}</p>}
      {result && typeof result === "object" && (
        <>
          <p role="status">{formatDateTime(result.window_start)} – {formatDateTime(result.window_end)}</p>
          <div className={styles.scroll} role="region" aria-label={title} tabIndex={0}>
            <table aria-label={title}>
              <thead><tr>
                <th scope="col">{zh ? "通道" : "Channel"}</th>
                {headings.map(label => <th scope="col" key={label}>{label}</th>)}
              </tr></thead>
              <tbody>
                {channels.map((channel, index) => (
                  <tr key={channel}>
                    <th scope="row">{labels[index]}</th>
                    {metrics.map(metric => {
                      const count = result[channel]?.[metric];
                      return <td key={metric} className={count == null ? styles.unknown : undefined}>
                        {count == null ? (zh ? "未知" : "Unknown") : count.toLocaleString(locale)}
                      </td>;
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p>{!policy && (zh ? "选择已发布策略可查看普通运行。 " : "Select a published policy for ordinary runs. ")}
            {zh ? "交互卡片属于教练，通道间请勿相加。语音可判不代表答对，卡片可判不代表已展示。"
              : "UI cards are part of Coach. Don’t add channels together. Judgeable voice answers may be incorrect, and judgeable cards may never have been displayed."}</p>
        </>
      )}
    </section>
  );
}
