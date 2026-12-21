"use client";

import { useState } from "react";
import { ErrorState, LoadingState } from "@/components/ui/states";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { getCalibrationDiagnostics } from "@/lib/api/evaluation";

export default function CalibrationDiagnostics({ runId }: { runId: string }) {
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  const [open, setOpen] = useState(false);
  const { data, loading, error, reload } = useWorkspaceData(
    auth => getCalibrationDiagnostics(auth, runId), open ? `calibration:${runId}` : "",
  );
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 4 });

  return (
    <details className="technical-details" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{zh ? "误放风险诊断" : "False pass diagnostics"}</summary>
      <div className="technical-details-content">
        {loading && <LoadingState />}
        {error && <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={reload} />}
        {data && !Object.values(data).some(Boolean) && (
          <span>{zh ? "此报告未提供误放诊断。" : "No diagnostics available for this report."}</span>
        )}
        {data && (["baseline", "baselineFamilies", "drift", "driftFamilies"] as const).map(source => {
          const stats = data[source];
          if (!stats) return null;
          const family = source.endsWith("Families");
          const title = source.startsWith("baseline") ? (zh ? "校准基线" : "Baseline") : (zh ? "最近漂移检查" : "Latest drift check");
          return (
            <div key={source}>
              <strong>{title} · {family ? (zh ? "按家族" : "By family") : (zh ? "按样本" : "By sample")}</strong>
              <div>{family ? (zh ? "含人工拒绝的家族数" : "Families with rejections") : (zh ? "人工拒绝数" : "Human rejections")} {stats.reject_count}</div>
              <div>{family ? (zh ? "发生误放的家族数" : "Families with false passes") : (zh ? "其中误放数" : "False passes")} {stats.error_pass_count}</div>
              <div>{zh ? "误放率单侧 95% 上界" : "One-sided 95% upper bound on false pass rate"} {stats.upper_95 == null ? "—" : percent.format(stats.upper_95)}</div>
              <div>{zh ? "证据" : "Evidence"} <code>{stats.evidence}</code></div>
            </div>
          );
        })}
      </div>
    </details>
  );
}
