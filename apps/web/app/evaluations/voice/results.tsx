import { Panel } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import { useI18n } from "@/i18n/provider";
import type { MetricValueView } from "@/lib/api/evaluation";
import {
  checks, failures, intents, interviewMode, measured, stages, statuses, voiceFormat, type VoiceReport, type VoiceTurn,
} from "@/lib/voice-evaluation";
import css from "./voice.module.css";

const latency = ["first_sound", "server_audio", "local_silence"] as const;
const groups = {
  routing: ["intent_accuracy", "technical_dispatch_rate", "simple_bypass_rate", "retrieval_hit_rate"],
  quality: ["completion_rate", "script_match_rate", "project_probe_rate", "fact_pass_rate", "technical_pass_rate", "mean_estimated_cny"],
} as const;

function coverage(metric?: MetricValueView) {
  const target = metric?.details?.eligible;
  return metric && typeof target === "number" ? `${metric.sample_count} / ${target}` : "—";
}

export default function Results({ data }: { data: VoiceReport }) {
  const { locale, t, formatDateTime, formatNumber } = useI18n();
  const fmt = voiceFormat(locale);
  const { metrics } = data;
  const times = latency.map(key => {
    const median = metrics[`voice_${key}_p50_ms`];
    const p95 = key === "local_silence" ? null : measured(metrics[`voice_${key}_p95_ms`]);
    return { key, median, p50: measured(median), p95 };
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
        {statuses.map(s => <span key={s}>{t(`evaluation.voice.${s}`)} {formatNumber(data.statuses[s] ?? 0)}</span>)}
        <span>{t("evaluation.voice.updated")} {formatDateTime(data.generated_at)}</span>
      </div>
      <Panel title={t("evaluation.voice.latency")}>
        <div className={css.timing}>
          <div className={css.timingRow}>
            <span /><span className={css.trackSpace} />
            <span>P50</span><span>P95</span><span>{t("evaluation.voice.coverage")}</span>
          </div>
          {times.map(({ key, median, p50, p95 }) => (
            <div className={css.timingRow} key={key}>
              <span>{t(`evaluation.voice.${key}_ms`)}</span>
              <div className={css.trackSpace} aria-hidden="true">
                {p95 !== null && <div className={css.tail} style={{ width: p95 / max * 100 + "%" }} />}
                {p50 !== null && <div className={css.mid} style={{ width: p50 / max * 100 + "%" }} />}
              </div>
              <strong>{fmt.ms(p50)}</strong>
              <span>{fmt.ms(p95)}</span>
              <span>{coverage(median)}</span>
            </div>
          ))}
        </div>
        <p className={css.note}>{t("evaluation.voice.timingNote")}</p>
      </Panel>
      <div className={css.groups}>
        {(["routing", "quality"] as const).map(group => (
          <Panel key={group} title={t(`evaluation.voice.${group}`)}>
            <div className={css.legend}>{t("evaluation.voice.coverage")}</div>
            {groups[group].map(key => {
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
            {group === "quality" && <p className={css.note}>{t("evaluation.voice.probeNote")}</p>}
          </Panel>
        ))}
      </div>
      <p className={css.note}>{t("evaluation.voice.note")}</p>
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

function Turn({ turn }: { turn: VoiceTurn }) {
  const { locale, t, formatDateTime } = useI18n();
  const fmt = voiceFormat(locale);
  const m = turn.metrics;
  const mode = interviewMode(m.interview_mode);
  const flag = (item?: boolean) => typeof item === "boolean"
    ? t(item ? "evaluation.voice.yes" : "evaluation.voice.no") : "—";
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
