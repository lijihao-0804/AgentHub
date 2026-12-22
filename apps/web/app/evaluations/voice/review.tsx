import StatusBadge from "@/components/ui/status-badge";
import { useI18n } from "@/i18n/provider";
import { gateReasons, type VoiceGate, type VoiceGateReason } from "@/lib/voice-evaluation";
import css from "./voice.module.css";

export function Review({ gate, reasons }: { gate: VoiceGate; reasons: VoiceGateReason[] }) {
  const { t, locale } = useI18n();
  const flags = reasons.filter(reason => gateReasons.includes(reason));
  return (
    <span className={css.review}>
      <StatusBadge status={gate} label={t(`evaluation.voice.gate.${gate}`)}
        tone={gate === "review" ? "warning" : gate === "within" ? "success" : "neutral"} />
      {flags.length > 0 && <span>{flags.map(reason => t(`evaluation.voice.reason.${reason}`))
        .join(locale === "zh-CN" ? "、" : ", ")}</span>}
    </span>
  );
}

export function shortId(value: string) {
  return `${value.slice(0, 8)}…${value.slice(-4)}`;
}
