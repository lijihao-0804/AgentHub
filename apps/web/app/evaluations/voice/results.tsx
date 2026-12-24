import { Panel } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import { useI18n } from "@/i18n/provider";
import type { MetricValueView } from "@/lib/api/evaluation";
import {
  checks, failures, intents, interviewMode, measured, stages, statuses, voiceFormat,
  voiceLatency, voiceMetricGroups, type VoiceCohort, type VoiceReport, type VoiceTurn,
} from "@/lib/voice-evaluation";
import { Review, shortId } from "./review";
import css from "./voice.module.css";

type GroupFilter = (version: string, profile: string) => void;

function coverage(metric?: MetricValueView) {
  const target = metric?.details?.eligible;
  return metric && typeof target === "number" ? `${metric.sample_count} / ${target}` : "—";
}

export default function Results({ data, onFilter }: { data: VoiceReport; onFilter: GroupFilter }) {
  const { locale, t, formatNumber } = useI18n();
  const fmt = voiceFormat(locale);
  const { metrics } = data;
  const times = voiceLatency.map(key => {
    const median = metrics[`voice_${key}_p50_ms`];
    const tail = metrics[`voice_${key}_p95_ms`];
    return { key, median, tail, p50: measured(median), p95: measured(tail) };
  });
  const max = Math.max(1, ...times.flatMap(row => [row.p50 ?? 0, row.p95 ?? 0]));

  function unavailable(metric?: MetricValueView) {
    if (metric?.reason === "independent_listening_required") return t("evaluation.voice.listening");
    if (metric?.reason === "no_eligible_turns") return t("evaluation.voice.none");
    return t("evaluation.voice.missing");
  }

  return (
    <div className={css.report}>
      <div className={css.summary}>
        <strong>{t("evaluation.voice.total")} {formatNumber(data.total)}</strong>
        {statuses.map(s => <span key={s} data-status={data.statuses[s] ? s : undefined}>
          {t(`evaluation.voice.${s}`)} <b>{formatNumber(data.statuses[s] ?? 0)}</b>
        </span>)}
      </div>
      {data.continuity && <Continuity data={data} />}
      <Panel title={t("evaluation.voice.latency")} actions={
        <span className={css.key}><i />P50 <i />P95</span>
      }>
        <div className={css.timing}>
          <div className={css.timingRow}>
            <span /><span className={css.trackSpace} />
            <span>P50</span><span>P95</span><span>{t("evaluation.voice.coverage")}</span>
          </div>
          {times.map(({ key, median, tail, p50, p95 }) => (
            <div className={css.timingRow} key={key} data-stage={key}>
              <span>{t(`evaluation.voice.${key}_ms`)}</span>
              <div className={css.trackSpace} aria-hidden="true">
                {p95 !== null && <div className={css.tail} style={{ width: p95 / max * 100 + "%" }} />}
                {p50 !== null && <div className={css.mid} style={{ width: p50 / max * 100 + "%" }} />}
              </div>
              <strong>{fmt.ms(p50)}</strong>
              <span>{fmt.ms(p95)}</span>
              <span>{tail && coverage(tail) !== coverage(median)
                ? <>P50 {coverage(median)}<br />P95 {coverage(tail)}</>
                : coverage(median)}</span>
            </div>
          ))}
        </div>
        <p className={css.note}>{t("evaluation.voice.timingNote")}</p>
        {data.continuity && <p className={css.note}>{locale === "zh-CN"
          ? "服务端接续跨度包含开场白。静音指标保留历史口径，主动打断样本见上方会话面板。"
          : "Server handoff includes the opening. The original silence series retains its historical scope. See the session panel for confirmed playback cancellations."}</p>}
      </Panel>
      <Cohorts rows={data.cohorts ?? []} onFilter={onFilter} />
      <div className={css.groups}>
        {(["quality", "routing", "coaching"] as const).map(group => (
          <Panel key={group} title={t(`evaluation.voice.${group}`)}
            actions={<span className={css.note}>{t("evaluation.voice.coverage")}</span>}>
            {voiceMetricGroups[group].map(key => {
              const metric = metrics[`voice_${key}`];
              const value = measured(metric);
              return (
                <div key={key} className={css.metric}>
                  <span>{t(`evaluation.voice.${key}`)}</span>
                  {value === null ? <span>{unavailable(metric)}</span>
                    : <strong>{key === "mean_estimated_cny" ? fmt.cost(value) : fmt.rate(value)}</strong>}
                  <span>{coverage(metric)}</span>
                </div>
              );
            })}
            {group === "quality" && <p className={css.note}>{t("evaluation.voice.probeNote")} {t("evaluation.voice.note")}</p>}
            {group === "coaching" && <>
              <p className={css.note}>{t("evaluation.voice.coachingNote")}</p>
              <PracticeEvidence turns={data.turns.slice(0, 50)} />
            </>}
          </Panel>
        ))}
      </div>
      <Panel title={t("evaluation.voice.recent")} actions={<span className={css.note}>{t("evaluation.voice.limit")}</span>}>
        <div className={css.summary}>
          {intents.map(i => <span key={i}>{t(`evaluation.voice.${i}`)} {formatNumber(data.intents[i] ?? 0)}</span>)}
        </div>
        <div className={css.columns} aria-hidden="true">
          {(["time", "intent", "expert_called", "first_sound_ms", "status"] as const).map(k =>
            <span key={k}>{t(`evaluation.voice.${k}`)}{k === "intent" && <span className={css.mode}>{t("evaluation.voice.mode")}</span>}</span>)}
        </div>
        {data.turns.slice(0, 50).map(turn => <Turn key={turn.turn_id} turn={turn} />)}
      </Panel>
    </div>
  );
}

function Continuity({ data }: { data: VoiceReport }) {
  const { locale, formatNumber: n } = useI18n();
  const zh = locale === "zh-CN";
  const { continuity: c, metrics: m } = data;
  if (!c) return null;
  const ms = voiceFormat(locale).ms;
  const missing = [
    ["session_task_success_rate", "任务完成率缺少独立结果", "Task success needs independent outcomes"],
    ["first_useful_ms", "首条有效信息缺少播放标注", "Useful speech needs playback annotations"],
    ["playout_gap_ms", "接续空窗缺少客户端分段时间", "Playback gaps need client segment boundaries"],
    ["text_voice_delta", "同题差异缺少配对文字成绩", "Voice deltas need paired text scores"],
  ] as const;
  return (
    <Panel title={zh ? "会话连续性" : "Session continuity"} actions={<span className={css.note}>
      {zh ? "可分组轮次" : "Groupable turns"} {n(c.covered_turns)} / {n(data.total)}
    </span>}>
      <div className={css.summary}>
        <strong>{zh ? "会话" : "Sessions"} {n(c.sessions)}</strong>
        <span>{zh ? "多轮" : "Multi-turn"} {n(c.multi_turn)}</span>
        <span>{zh ? "含失败、取消或未知" : "With failures, cancellations or unknowns"} {n(c.with_non_success)}</span>
        <span>{zh ? "练习后复盘 / 有练习记录" : "Practice then review / marked"} {n(c.practice_to_review)} / {n(c.practice)}</span>
        <span>{zh ? "重复追问 / 有判定" : "Repeated probe / assessed"} {n(c.repeat_detected)} / {n(c.repeat_checked)}</span>
      </div>
      <p className={css.note}>{zh
        ? "仅统计筛选窗口内同一会话、线程、版本和配置的片段。复盘须晚于练习，复盘或轮次成功均不能证明任务完成。"
        : "Filtered fragments are split by conversation, thread, version and profile. A later review or a successful turn cannot establish task success."}</p>
      {[
        ["cancelled_first_sound", zh ? "主动取消轮次的客户端首声" : "Client first sound on explicit cancellations"],
        ["interruption", zh ? "已播放轮次的打断至本地静音" : "Mute after playback cancellation"],
      ].map(([key, label]) => {
        const median = m["voice_" + key + "_p50_ms"];
        const tail = m["voice_" + key + "_p95_ms"];
        return <div key={key} className={css.metric}>
          <span>{label} · P50 / P95</span>
          <strong>{ms(measured(median))} / {ms(measured(tail))}</strong>
          <span>{coverage(tail)}</span>
        </div>;
      })}
      {!m.voice_interruption_p95_ms?.sample_count && <p className={css.note}>
        {Number(m.voice_interruption_p95_ms?.details?.eligible) > 0
          ? (zh ? "缺少客户端静音回报。" : "Missing client mute reports.")
          : (zh ? "没有同时记录客户端首声和主动取消的轮次。" : "No explicit cancellations with client playback evidence.")}
      </p>}
      <div className={css.practice}>
        <strong>{zh ? "暂不可评估 · 覆盖" : "Unavailable · coverage"}</strong>
        {missing.map(([key, cn, en]) => {
          const metric = m["voice_" + key];
          return <p key={key} className={css.note}>
            {zh ? cn : en} · {metric?.status === "NOT_APPLICABLE"
              ? (zh ? "无适用样本" : "No eligible observations") : coverage(metric)}
          </p>;
        })}
      </div>
    </Panel>
  );
}

function PracticeEvidence({ turns }: { turns: VoiceTurn[] }) {
  const { locale, formatNumber: n } = useI18n();
  const zh = locale === "zh-CN";
  // A mode alone cannot establish consent. Count explicit records in the
  // recent sample only, never infer a session count or a completion rate.
  const marked = turns.filter(turn => typeof turn.metrics.practice_finished === "boolean");
  const reviews = marked.filter(turn => turn.metrics.practice_finished).length;
  return (
    <div className={css.practice}>
      <strong>{zh ? "授权模拟面试" : "Opt-in practice"}</strong>
      <p className={css.note}>{marked.length
        ? (zh ? `最近 ${n(turns.length)} 轮中，${n(marked.length)} 轮有授权面试记录，其中 ${n(reviews)} 轮进入复盘。`
          : `In the latest ${n(turns.length)} turns, ${n(marked.length)} have a practice record and ${n(reviews)} reached review.`)
        : (zh ? "最近轮次中没有授权面试记录。" : "No opt-in practice records in recent turns.")}
        {zh ? "此处不展示摘要和问答原文。" : " Briefs and dialogue stay out of this report."}
      </p>
    </div>
  );
}

function Cohorts({ rows, onFilter }: { rows: VoiceCohort[]; onFilter: GroupFilter }) {
  const { t, locale, formatNumber } = useI18n();
  const fmt = voiceFormat(locale);
  const zh = locale === "zh-CN";
  const labels = zh
    ? ["版本 / 配置", "成功 / 总数", "首声样本", "首声 P50 / P95", "服务端 P50", "失败率", "均价", "复核提示"]
    : ["Version / profile", "Success / total", "First sound n", "First sound P50 / P95", "Server P50", "Failure rate", "Mean cost", "Review"];
  return (
    <Panel title={t("evaluation.voice.cohorts")} actions={<span className={css.note}>
      {zh ? "同一时段内最近 12 组" : "Up to 12 latest groups in this window"}
    </span>}>
      {rows.length === 0 ? <p className={css.note}>
        {zh ? "当前轮次没有可比较的版本和配置记录。" : "No version and profile pairs are available for these turns."}
      </p> : <>
        <table className={css.cohorts}>
          <thead><tr>{labels.map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
          <tbody>{rows.slice(0, 12).map(row => {
            const { agent_version_id: version, profile_hash: profile } = row;
            const counts = [
              `${formatNumber(row.success)} / ${formatNumber(row.total)}`, formatNumber(row.first_n),
              <span key="latency">{fmt.ms(row.first_p50_ms)}<br />{fmt.ms(row.first_p95_ms)}</span>,
              fmt.ms(row.server_p50_ms), fmt.rate(row.failure_rate), fmt.cost(row.mean_cost_cny),
            ];
            return (
              <tr key={version + profile}>
                <th scope="row">
                  <button type="button" className={css.pair}
                    aria-label={`${zh ? "筛选本组" : "Filter to group"} ${version} / ${profile}`}
                    title={`${version} / ${profile}`} onClick={() => onFilter(version, profile)}>
                    <span>{shortId(version)}</span><span>{shortId(profile)}</span>
                  </button>
                </th>
                {counts.map((value, i) => <td key={labels[i + 1]}>
                  <span className={css.mobile}>{labels[i + 1]}</span>{value}
                </td>)}
                <td><Review gate={row.gate} reasons={row.reasons} /></td>
              </tr>
            );
          })}</tbody>
        </table>
        <p className={css.note}>
          {zh ? "点版本或配置可筛选该组。失败率计入结果未知的轮次，排除取消的轮次。"
            : "Select a pair to filter. Failure rate includes unknown outcomes and excludes cancellations. "}
          {t("evaluation.voice.gateNote")}
        </p>
      </>}
    </Panel>
  );
}

function Turn({ turn }: { turn: VoiceTurn }) {
  const { locale, t, formatDateTime } = useI18n();
  const fmt = voiceFormat(locale);
  const m = turn.metrics;
  const mode = interviewMode(m.interview_mode);
  const flag = (item?: boolean) => typeof item === "boolean"
    ? t(item ? "evaluation.voice.yes" : "evaluation.voice.no") : "—";
  const tokenCount = (value: unknown) =>
    typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : "—";
  const intent = (item?: VoiceTurn["metrics"]["intent"]) => item && intents.includes(item)
    ? t(`evaluation.voice.${item}`) : "—";
  return (
    <details className={css.turn}>
      <summary>
        <time dateTime={turn.created_at}>{formatDateTime(turn.created_at)}</time>
        <span>
          {intent(m.intent)}
          <span className={css.mode}>
            <span className="sr-only">{t("evaluation.voice.mode")} </span>
            {mode ? t(`evaluation.voice.${mode}`) : "—"}
          </span>
          {typeof m.practice_finished === "boolean" && <span className={css.mode}>
            {locale === "zh-CN"
              ? (m.practice_finished ? "授权面试复盘" : "授权面试")
              : (m.practice_finished ? "Practice review" : "Opt-in practice")}
          </span>}
        </span>
        <span><span className={css.mobile}>{t("evaluation.voice.expert_called")} </span>{flag(m.expert_called)}</span>
        <span><span className={css.mobile}>{t("evaluation.voice.first_sound_ms")} </span>{fmt.ms(m.first_sound_ms)}</span>
        <StatusBadge status={turn.status} label={t(`evaluation.voice.${turn.status}`)} />
      </summary>
      <dl className={css.fields}>
        {m.failure_code && failures.includes(m.failure_code) &&
          <div><dt>{t("evaluation.voice.failure")}</dt><dd>{t(`evaluation.voice.${m.failure_code}`)}</dd></div>}
        <div><dt>{t("evaluation.voice.reference")}</dt><dd>{intent(m.reference_intent)}</dd></div>
        <div><dt>{t("evaluation.voice.evidence")}</dt><dd>{m.evidence_count ?? "—"}</dd></div>
        {m.tts_wait && ["response", "first_audio", "more_audio", "receipt"].includes(m.tts_wait) &&
          <div><dt>{t("evaluation.voice.tts_timeout")}</dt><dd>{t(`evaluation.voice.wait_${m.tts_wait}`)}</dd></div>}
        {m.reasoning_requested && <div><dt>{t("evaluation.voice.reasoning_tokens")}</dt>
          <dd>{m.reasoning_tokens ?? "—"}</dd></div>}
        {m.foreground_called === true && <div><dt>{t("evaluation.voice.foreground_tokens")}</dt>
          <dd>{tokenCount(m.foreground_in)} / {tokenCount(m.foreground_out)}</dd></div>}
        {m.tts_started != null && <div><dt>{t("evaluation.voice.speech_segments")}</dt>
          <dd>{m.tts_finished ?? "—"} / {m.tts_started}</dd></div>}
        {checks.map(key => <div key={key}><dt>{t(`evaluation.voice.${key}`)}</dt><dd>{flag(m[key])}</dd></div>)}
        {stages.map(key => <div key={key}><dt>{t(`evaluation.voice.${key}`)}</dt><dd>{fmt.ms(m[key])}</dd></div>)}
        <div><dt>{t("evaluation.voice.estimate")}</dt><dd>{m.usage_complete ? fmt.cost(turn.estimated_cny) : "—"}</dd></div>
        <div><dt>{t("evaluation.voice.turn")}</dt><dd>{turn.turn_id}</dd></div>
        <div><dt>{t("evaluation.voice.version")}</dt><dd>{turn.agent_version_id}</dd></div>
        <div><dt>{t("evaluation.voice.profile")}</dt><dd>{turn.profile_hash}</dd></div>
      </dl>
    </details>
  );
}
