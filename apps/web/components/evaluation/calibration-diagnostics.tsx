"use client";

import { useState } from "react";
import CalibrationBallot from "@/components/evaluation/calibration-ballot";
import { ErrorState, LoadingState } from "@/components/ui/states";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { getCalibrationDiagnostics, type ReviewSlice } from "@/lib/api/evaluation";

type Pair = ReviewSlice["reviewer_a_vs_b"];
const validCount = (value: number) => Number.isSafeInteger(value) && value >= 0;
const count = (value: number) => validCount(value) ? value : "—";
const evidenceCodes = ["INSUFFICIENT_SAMPLE", "OBSERVED_RATE_ABOVE_LIMIT", "WITHIN_LIMIT_IF_IID"];

type Props = { runId: string; labeling?: boolean; onResolved?: () => Promise<void> };

export default function CalibrationDiagnostics({ runId, labeling = false, onResolved }: Props) {
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  const [open, setOpen] = useState(false);
  const { data, loading, error, reload } = useWorkspaceData(
    auth => getCalibrationDiagnostics(auth, runId, { includeOverlap: true, includeReliability: true }), open && !labeling ? `calibration:${runId}` : "",
  );
  const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 4 });
  const decimal = new Intl.NumberFormat(locale, { maximumFractionDigits: 4 });
  const rate = (value: number | null) =>
    typeof value === "number" && value >= 0 && value <= 1 ? percent.format(value) : "—";
  const paired = (p: Pair) => validCount(p?.paired) && validCount(p?.total) && p.paired <= p.total;
  const coverage = (p: Pair) =>
    paired(p) && p.total > 0 ? `${p.paired}/${p.total} (${rate(p.coverage)})` : "—";
  const agreement = (p: Pair) => paired(p) && p.paired > 0 ? rate(p.agreement) : "—";
  const hasKappa = (p?: Pair): p is Pair & { cohen_kappa: number } => !!p && paired(p) && p.paired > 0 &&
    typeof p.cohen_kappa === "number" && Math.abs(p.cohen_kappa) <= 1;
  const kappa = (p: Pair) => hasKappa(p) ? decimal.format(p.cohen_kappa) : "—";
  const panel = data?.panelReliability;
  const recheck = data?.recheckMode;
  const points = (value: number) => decimal.format(value * 100);
  const overlap = data?.reviewOverlap;
  const advisory = data?.reviewAdvisory;
  const advice = advisory === "MISSING_PAIRS" ? (zh ? "缺少成对评审结果。" : "Paired reviews are missing.")
    : advisory === "LOW_AGREEMENT" ? (hasKappa(overlap?.HOLDOUT?.reviewer_a_vs_b)
      ? (zh ? "留出集初审 κ 低于要求。" : "HOLDOUT reviewer κ is below the threshold.")
      : (zh ? "无法估计留出集初审 κ，请核对配对数量和标签分布。" :
        "HOLDOUT reviewer κ cannot be estimated. Check the paired counts and label distribution."))
    : advisory === "LOW_SUPPORT" ? (zh ? "有效样本不足。" : "Limited sample support.")
    : advisory === "REVIEW_ONLY" ? (zh ? "仅供复核。" : "For review only.") : null;

  function row(label: string, read: (slice: ReviewSlice) => string | number) {
    return <tr>
      <th scope="row">{label}</th>
      <td>{overlap?.DEV ? read(overlap.DEV) : "—"}</td>
      <td>{overlap?.HOLDOUT ? read(overlap.HOLDOUT) : "—"}</td>
    </tr>;
  }

  if (labeling) return (
    <details className="technical-details" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{zh ? "双人盲评与仲裁" : "Blind review and adjudication"}</summary>
      {open && <CalibrationBallot runId={runId} onResolved={onResolved} />}
    </details>
  );

  return (
    <details className="technical-details" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{zh ? "误放风险诊断与双人盲评" : "False pass diagnostics and blind review"}</summary>
      <div className="technical-details-content">
        {loading && <LoadingState />}
        {error && <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={reload} />}
        {data && !recheck && !panel && !overlap && !advice && !data.baseline && !data.baselineFamilies && !data.drift && !data.driftFamilies && (
          <span>{zh ? "此报告未提供误放诊断。" : "No diagnostics available for this report."}</span>
        )}
        {(overlap || advice || panel) && <>
          <strong>{zh ? "双人盲评与模型对照" : "Blind review and model comparison"}</strong>
          <div className="state-hint">
            {advice && <strong>{advice} </strong>}
            {zh ? "此处无法核实模型预测的来源。结果仅供诊断，不代表发布决定。" :
              "The source of the model predictions cannot be verified here. These diagnostics do not determine release."}
          </div>
          {overlap && <>
            <div className="cross-domain-comparison">
              <table aria-label={zh ? "双人盲评一致性" : "Blind review agreement"}>
                <thead><tr>
                  <th scope="col">{zh ? "指标" : "Metric"}</th>
                  <th scope="col">DEV</th><th scope="col">HOLDOUT</th>
                </tr></thead>
                <tbody>
                  {row(zh ? "初审一致率" : "Reviewer agreement", s => agreement(s.reviewer_a_vs_b))}
                  {row(zh ? "初审 κ" : "Reviewer κ", s => kappa(s.reviewer_a_vs_b))}
                  {row(zh ? "初审配对覆盖率" : "Review coverage", s => coverage(s.reviewer_a_vs_b))}
                </tbody>
                <tbody>
                  {row(zh ? "模型与终裁一致率" : "Model agreement with final decision", s => agreement(s.model_vs_gold))}
                  {row(zh ? "模型与终裁 κ" : "Model vs final κ", s => kappa(s.model_vs_gold))}
                  {row(zh ? "模型与终裁配对覆盖率" : "Model coverage", s => coverage(s.model_vs_gold))}
                </tbody>
                <tbody>
                  {row(zh ? "初审分歧数" : "Review disputes", s => count(s.disputed?.total))}
                  {row(zh ? "模型通过 / 拒绝" : "Model pass / reject", s =>
                    `${count(s.disputed?.model_pass)} / ${count(s.disputed?.model_reject)}`)}
                  {row(zh ? "模型通过占比" : "Model pass share", s =>
                    validCount(s.disputed?.model_votes) && s.disputed.model_votes > 0 ? rate(s.disputed.model_pass_rate) : "—")}
                  {row(zh ? "缺少模型预测" : "Missing predictions", s => count(s.disputed?.missing_model))}
                </tbody>
              </table>
            </div>
            <div className="state-hint">{zh ?
              "覆盖率为有效配对数占该切片样本数的比例。一致率和 κ 仅用有效配对。模型倾向仅统计初审分歧样本，通过占比排除缺失预测。破折号表示数据缺失或无法计算。" :
              "Coverage shows valid pairs out of all samples in each split. Agreement and κ use valid pairs only. Model preferences cover disputed reviews only. Pass share excludes missing predictions. A dash means the metric is unavailable."}</div>
          </>}
        </>}
        {panel && <section style={{ minWidth: 0, overflowWrap: "anywhere", fontVariantNumeric: "tabular-nums" }}>
          <strong>{zh ? "HOLDOUT 基线独立初审 · 一致率差" : "HOLDOUT independent baseline reviews · Agreement gap"}{" "}
            {points(panel.model_minus_human)} {zh ? "个百分点" : "pp"}</strong>{" · "}
          <span>{zh ? "按题族配对的 95% 区间" : "Paired 95% CI by family"}{" "}
            {panel.delta_ci95 === null ? "—" :
              `[${points(panel.delta_ci95[0])}, ${points(panel.delta_ci95[1])}] ${zh ? "个百分点" : "pp"}`}</span>
          <div>{zh ? "模型与单名评者" : "Model vs one reviewer"} {rate(panel.model_vs_single_agreement)}
            {" − "}{zh ? "评者间" : "Between reviewers"} {rate(panel.human_pairwise_agreement)}</div>
          <div>{zh ? `${panel.items} 题 · ${panel.families} 个留出题族 · ${panel.votes} 票` :
            `${panel.items} items · ${panel.families} holdout families · ${panel.votes} votes`}
            {" · "}Krippendorff α {panel.krippendorff_alpha === null ? "—" : decimal.format(panel.krippendorff_alpha)}
            {" · "}{zh ? "基线预测覆盖率" : "Baseline prediction coverage"} {rate(panel.coverage)}</div>
          <div className="state-hint">
            {panel.source === "DECLARED_PANEL"
              ? (zh ? "评审资质由具备评测管理权限的创建者声明，平台未独立核验身份或资质。" :
                "The creator with evaluation management permission declared reviewer qualifications. The platform has not independently verified identity or qualifications.")
              : (zh ? "仅按账号区分评者，未核验身份或资质。" : "Accounts only. Identity and qualifications are unverified.")}
            {zh ? "仅供诊断。基线统计不反映最新漂移，也不证明校准当前有效。" :
              " Diagnostics only. Baseline statistics do not establish current calibration validity or reflect the latest drift check."}
          </div>
          <div className="state-hint">
            {zh ? "逐题等权，模型缺失或弃判计零。两名初审者意见相反时，模型选任一方都得半分。正差值不能证明模型优于专家。" :
              "Each item has equal weight. Missing predictions and abstentions score zero. When two reviewers disagree, either binary choice earns half credit. A positive gap does not establish model superiority over experts."}
            {panel.delta_ci95 !== null && (zh ?
              "区间假设题族相互独立，仅重采样题族，评者固定，不能推广到其他评者。" :
              " The interval assumes independent families and resamples only families, holding reviewers fixed. It cannot be generalized to other reviewers.")}
          </div>
        </section>}
        {recheck && <div className="state-hint">
          <strong>{zh ? "复查方式" : "Recheck method"}</strong>{" "}
          {recheck === "RECREATE_AT_EXPIRY"
            ? (zh ? "到期须新建校准批次。" : "Create a new calibration batch at expiry.")
            : (zh ? "已绑定复查执行器，调度状态未知。" : "A recheck worker is bound. Scheduling status is unknown.")}
        </div>}
        {data && (["baseline", "baselineFamilies", "drift", "driftFamilies"] as const).map(source => {
          const stats = data[source];
          if (!stats) return null;
          const family = source.endsWith("Families");
          const title = source.startsWith("baseline") ? (zh ? "校准基线" : "Baseline") : (zh ? "最近漂移检查" : "Latest drift check");
          return (
            <div key={source}>
              <strong>{title} · {family ? (zh ? "按家族" : "By family") : (zh ? "按样本" : "By sample")}</strong>
              <div>{family ? (zh ? "含人工拒绝的家族数" : "Families with rejections") : (zh ? "人工拒绝数" : "Human rejections")} {count(stats.reject_count)}</div>
              <div>{family ? (zh ? "发生误放的家族数" : "Families with false passes") : (zh ? "其中误放数" : "False passes")} {count(stats.error_pass_count)}</div>
              <div>{zh ? "误放率单侧 95% 上界" : "One-sided 95% upper bound on false pass rate"} {rate(stats.upper_95)}</div>
              <div>{zh ? "证据" : "Evidence"} <code>{evidenceCodes.includes(stats.evidence) ? stats.evidence : "—"}</code></div>
            </div>
          );
        })}
      </div>
    </details>
  );
}
