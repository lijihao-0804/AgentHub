import { EmptyState, Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import {
  confusionColumns, confusionRows, type VoiceBenchmark, type VoiceFidelity,
} from "@/lib/voice-evaluation";
import { Review, shortId } from "./review";
import css from "./voice.module.css";

export default function Benchmarks({ reports, filtered }: { reports: VoiceBenchmark[]; filtered: boolean }) {
  const { locale, t } = useI18n();
  const zh = locale === "zh-CN";
  return (
    <div className={css.report}>
      <Panel title={t("evaluation.voice.benchmarks")} actions={
        <span className={css.note}>{zh ? "工作区只读报告" : "Read-only workspace reports"}</span>
      }>
        <p className={css.note}>
          {zh ? "盲听结果只按版本与配置筛选，单独统计。"
            : "Listening results are counted separately and filtered by version and profile only. "}
          {t("evaluation.voice.gateNote")}
        </p>
        {reports.length === 0 ? <EmptyState
          title={zh ? "没有匹配的盲听报告" : "No matching listening reports"}
          hint={filtered
            ? (zh ? "请重置版本和语音配置筛选。" : "Clear the version and voice profile filters.")
            : (zh ? "请确认此工作区已绑定可用的独立评测报告。" : "Check that this workspace has a linked evaluation report.")}
        /> : reports.map((report, i) => <ListeningReport
          key={report.experiment_id + report.agent_version_id + report.profile_hash + report.seal_id}
          report={report} expanded={i === 0} />)}
      </Panel>
    </div>
  );
}

function ListeningReport({ report: b, expanded }: { report: VoiceBenchmark; expanded: boolean }) {
  const { locale, t, formatNumber: n } = useI18n();
  const zh = locale === "zh-CN";
  const counts = [
    [zh ? "通过" : "Passed", b.passed],
    [zh ? "失败" : "Failed", b.failed],
    [zh ? "存疑" : "Uncertain", b.uncertain],
    [zh ? "出错" : "Errors", b.errors],
  ] as const;
  const sources = [
    [t("evaluation.voice.version"), b.agent_version_id],
    [t("evaluation.voice.profile"), b.profile_hash],
    [zh ? "实验 ID" : "Experiment ID", b.experiment_id],
    [zh ? "构建提交" : "Build commit", b.build],
    [zh ? "数据集摘要" : "Dataset hash", b.dataset_hash],
    [zh ? "评测器摘要" : "Evaluator hash", b.evaluator_hash],
    [zh ? "封存标识" : "Seal ID", b.seal_id],
  ];
  return (
    <details className={css.listening} open={expanded}>
      <summary>
        <span>
          <strong>{zh ? "实验" : "Experiment"} {shortId(b.experiment_id)}</strong>
          <span className={css.mode}>{zh ? "版本" : "Version"} {shortId(b.agent_version_id)}</span>
          <span className={css.mode}>{zh ? "配置" : "Profile"} {shortId(b.profile_hash)}</span>
        </span>
        <span className={css.counts}>
          <strong>{zh ? "样本" : "Samples"} {n(b.total)}</strong>
          {counts.map(([label, value]) => <span key={label}>{label} <b>{n(value)}</b></span>)}
        </span>
        <Review gate={b.gate} reasons={b.reasons} />
      </summary>
      <div className={css.outcomes}>
        <span>{zh ? "技术题通过 / 技术题总数" : "Technical passes / technical cases"}
          <strong>{b.technical_total ? n(b.technical_passed) : "—"} / {n(b.technical_total)}</strong>
        </span>
        <span>{zh ? "路由正确 / 样本总数" : "Correct routes / samples"}
          <strong>{b.total ? n(b.route_correct) : "—"} / {n(b.total)}</strong>
        </span>
      </div>
      <div className={css.analysis}>
        <div>
          <table className={css.matrix}>
            <caption>{zh ? "意图混淆矩阵" : "Intent confusion matrix"}</caption>
            <thead><tr>
              <th scope="col">{zh ? "真实 / 预测" : "True / predicted"}</th>
              {confusionColumns.map(key => <th key={key} scope="col">
                {key === "missing" ? (zh ? "缺失" : "Missing") : t(`evaluation.voice.${key}`)}
              </th>)}
            </tr></thead>
            <tbody>{confusionRows.map((key, i) => (
              <tr key={key}>
                <th scope="row">{t(`evaluation.voice.${key}`)}</th>
                {confusionColumns.map((column, j) => {
                  const value = b.confusion[i]?.[j];
                  return <td key={column} data-hit={value > 0 ? i === j : undefined}>
                    {Number.isInteger(value) ? n(value) : "—"}
                  </td>;
                })}
              </tr>
            ))}</tbody>
          </table>
          <p className={css.note}>{zh ? "行表示真实意图，列表示预测结果。对角线为路由正确的样本数。"
            : "Rows show true intents. Columns show predictions. Diagonal counts are correct routes."}</p>
        </div>
        <Fidelity asr={b.asr} tts={b.tts} total={b.total} />
      </div>
      <details className={css.source}>
        <summary>{zh ? "查看实验来源与封存标识" : "Experiment source and seal"}</summary>
        <dl className={css.fields}>
          {sources.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
        </dl>
      </details>
    </details>
  );
}

function Fidelity({ asr, tts, total }: Pick<VoiceBenchmark, "asr" | "tts" | "total">) {
  const { locale, formatNumber: n } = useI18n();
  const zh = locale === "zh-CN";
  const rows = [
    [zh ? "有证据的样本对 / 全部" : "Observed pairs / total", (v: VoiceFidelity) => n(v.pairs) + " / " + n(total)],
    [zh ? "错字 / 参考字数" : "Errors / reference chars", (v: VoiceFidelity) =>
      v.pairs ? `${n(v.errors)} / ${n(v.chars)}` : "—"],
    [zh ? "术语命中 / 术语总数" : "Term hits / terms", (v: VoiceFidelity) =>
      v.pairs ? `${v.terms ? n(v.term_hits) : "—"} / ${n(v.terms)}` : "—"],
    [zh ? "数字变化" : "Number changes", (v: VoiceFidelity) => v.pairs ? n(v.number_changed) : "—"],
    [zh ? "否定变化" : "Negation changes", (v: VoiceFidelity) => v.pairs ? n(v.negation_changed) : "—"],
  ] as const;
  return (
    <div>
      <table className={css.fidelity}>
        <caption>{zh ? "识别与合成回听" : "Recognition and synthesis playback"}</caption>
        <thead><tr>
          <th scope="col">{zh ? "证据" : "Evidence"}</th>
          <th scope="col">{zh ? "识别 ASR" : "ASR"}</th>
          <th scope="col">{zh ? "合成 TTS" : "TTS"}</th>
        </tr></thead>
        <tbody>{rows.map(([title, value]) => <tr key={title}>
          <th scope="row">{title}</th><td>{value(asr)}</td><td>{value(tts)}</td>
        </tr>)}</tbody>
      </table>
      <p className={css.note}>{zh
        ? "数字和否定变化按各环节有证据的样本对计数。缺少配对时显示 —。两列可能覆盖不同题目，无法据此比较同题文字与语音的任务成功率。"
        : "Number and negation changes count observed pairs per stage. A dash means no paired evidence. The columns may cover different items and cannot establish a paired text vs voice success delta."}</p>
    </div>
  );
}
