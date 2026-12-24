"use client";

import { useEffect, useRef, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import { getBlindPacket, submitBlindPacket, type BlindPacket, type BlindVote } from "@/lib/api/evaluation";

const draftMs = 15 * 60_000;
const warningMs = 2 * 60_000;
type Phase = "idle" | "loading" | "editing" | "confirm" | "sending" | "accepted" | "failed" | "conflict" | "expired" | "WAIT" | "DONE";

type Props = { runId: string; onResolved?: () => Promise<void> };

export default function CalibrationBallot({ runId, onResolved }: Props) {
  const { sessionId, userId, workspaceId, connected, permissions } = useFrontendSession();
  if (!connected || !permissions?.includes("evaluation_manage")) return null;
  return <Ballot key={JSON.stringify([workspaceId, userId, sessionId, runId])} runId={runId} onResolved={onResolved} />;
}

function Ballot({ runId, onResolved }: Props) {
  const { locale } = useI18n();
  const tr = (zh: string, en: string) => locale === "zh-CN" ? zh : en;
  const auth = useFrontendSession();
  const [phase, setPhase] = useState<Phase>("idle");
  const [packet, setPacket] = useState<BlindPacket | null>(null);
  const [labels, setLabels] = useState<Record<string, BlindVote>>({});
  const [index, setIndex] = useState(0);
  const [warning, setWarning] = useState(false);
  const request = useRef<AbortController | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const deadline = useRef(0);

  function dispose() {
    request.current?.abort();
    request.current = null;
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    deadline.current = 0;
  }

  function clear(next: Phase) {
    dispose();
    setPacket(null);
    setLabels({});
    setIndex(0);
    setWarning(false);
    setPhase(next);
  }

  useEffect(() => {
    const leave = () => clear("idle");
    const wake = () => { touch(); };
    window.addEventListener("pagehide", leave);
    window.addEventListener("focus", wake);
    document.addEventListener("visibilitychange", wake);
    return () => {
      dispose();
      window.removeEventListener("pagehide", leave);
      window.removeEventListener("focus", wake);
      document.removeEventListener("visibilitychange", wake);
    };
  }, []);

  // Interactions check the same deadline. Only the warning action extends a live draft.
  function touch(extend = false) {
    if (!deadline.current) return false;
    const now = Date.now();
    if (now >= deadline.current) {
      clear("expired");
      return false;
    }
    if (extend && deadline.current - now <= warningMs) deadline.current = now + draftMs;
    const left = deadline.current - now;
    setWarning(left <= warningMs);
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = setTimeout(() => touch(), left > warningMs ? left - warningMs : left);
    return true;
  }

  function startWindow() {
    deadline.current = Date.now() + draftMs;
    touch();
  }

  async function act(submit: boolean) {
    if (request.current || (submit && (!packet || phase !== "confirm" || !touch()))) return;
    if (!submit) startWindow();
    const controller = new AbortController();
    request.current = controller;
    setPhase(submit ? "sending" : "loading");
    try {
      if (submit && packet) {
        await submitBlindPacket(auth, runId, controller.signal, packet, labels);
        if (controller.signal.aborted) return;
        if (Date.now() >= deadline.current) return clear("expired");
        clear("accepted");
        if (packet.stage === "RESOLVE") await onResolved?.();
      } else {
        const next = await getBlindPacket(auth, runId, controller.signal);
        if (controller.signal.aborted || !touch()) return;
        if (next.stage === "WAIT" || next.stage === "DONE") clear(next.stage);
        else {
          startWindow();
          setPacket(next);
          setPhase("editing");
        }
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        clear(error instanceof Error && error.message === "BLIND_PACKET_CONFLICT" ? "conflict" : "failed");
      }
    } finally {
      if (request.current === controller) request.current = null;
    }
  }

  const messages = {
    idle: tr("草稿仅在本页保留 15 分钟，到期前可手动续时。关闭即清空。", "Drafts stay on this page for 15 minutes. Extend before expiry. Closing clears them."),
    loading: tr("正在领取题组…", "Loading ballot…"),
    sending: tr("正在提交，请等待回执。", "Submitting. Wait for confirmation."),
    accepted: tr("已提交，草稿已清空。", "Submitted. Draft cleared."),
    failed: tr("无法确认当前状态，草稿已清空。请重新加载核对。", "Status unconfirmed. Draft cleared. Reload to check."),
    conflict: tr("当前题组已失效，草稿已清空。请重新加载。", "This ballot is no longer valid. Draft cleared. Reload to continue."),
    expired: tr("已超时并清空草稿，请重新加载核对。", "Session timed out. Draft cleared. Reload to check."),
    WAIT: tr("当前无可提交的任务。此状态无法确认上次提交是否成功或本轮是否结束。请刷新页面查看批次状态。",
      "No ballot is available to submit right now. This does not confirm a previous submission or the end of the batch. Refresh the page to check batch status."),
    DONE: tr("本轮校准已结束。", "This calibration has finished."),
    editing: "", confirm: "",
  };
  const total = packet?.samples.length ?? 0;
  const count = Object.keys(labels).length;
  const sample = packet?.samples[index];
  const resolving = packet?.stage === "RESOLVE";
  const move = (position: number) => { if (touch()) setIndex(position); };
  function nextUnrated() {
    if (!packet) return;
    for (let step = 1; step <= total; step++) {
      const pos = (index + step) % total;
      if (!labels[packet.samples[pos].slot]) return move(pos);
    }
  }
  const voteText = (vote: BlindVote) => vote === "PASS" ? tr("通过", "Pass") : tr("拒绝", "Reject");

  return <section className="calibration-ballot" aria-label={tr("匿名投票", "Blind ballot")}>
    <div role="status">{messages[phase]}</div>
    {warning && packet && (phase === "editing" || phase === "confirm") &&
      <div className="ballot-actions ballot-rubric"
        style={{ position: "sticky", top: "calc(var(--topbar-height) + .5rem)", zIndex: 1, background: "var(--surface)" }}>
        <span role="alert">{tr("草稿将在 2 分钟内清空。继续可从现在起保留 15 分钟，交票截止时间不变。",
          "Draft clears within 2 minutes. Continue for 15 minutes from now. The submission deadline stays the same.")}</span>
        <button type="button" onClick={() => touch(true)}>{tr("继续审阅", "Continue reviewing")}</button>
      </div>}
    {["idle", "failed", "conflict", "expired", "WAIT"].includes(phase) &&
      <button type="button" onClick={() => act(false)}>
        {phase === "idle" ? tr("领取盲评题组", "Load blind ballot") : tr("重新加载题组", "Reload ballot")}
      </button>}
    {packet && phase === "editing" && <>
      <div className="ballot-actions">
        <strong>{resolving ? tr("分歧仲裁", "Resolve disagreements") : tr("独立初审", "Independent review")}</strong>
        <span role="status">{tr("已判断", "Rated")} {count} / {total}</span>
      </div>
      <div className="ballot-rubric">
        <strong>{packet.rubric.name} · {packet.rubric.version}</strong>
        {Object.entries(packet.rubric.dimensions).map(([name, rule]) =>
          <div key={name}><b>{name}</b> {rule.trim() ? rule : tr("未提供", "Not provided")}</div>)}
      </div>
      {sample ? <>
        <div className="ballot-actions">
          <button type="button" disabled={!index} onClick={() => move(index - 1)}>{tr("上一题", "Previous")}</button>
          <select aria-label={tr("选择题目", "Select sample")} value={index} autoComplete="off"
            onChange={e => move(Number(e.target.value))}>
            {packet.samples.map((s, i) => <option key={s.slot} value={i}>
              {i + 1} / {total} · {labels[s.slot] ? voteText(labels[s.slot]) : tr("未判断", "Unrated")}
            </option>)}
          </select>
          <button type="button" disabled={index + 1 === total} onClick={() => move(index + 1)}>{tr("下一题", "Next")}</button>
          <button type="button" disabled={count === total} onClick={nextUnrated}>{tr("下一未判题", "Next unrated")}</button>
        </div>
        <dl aria-live="polite">
          <dt>{tr("题目", "Prompt")}</dt><dd dir="auto">{sample.prompt}</dd>
          <dt>{tr("待评回答", "Answer")}</dt><dd dir="auto">{sample.answer}</dd>
          {sample.reference !== null && <><dt>{tr("参考答案", "Reference")}</dt><dd dir="auto">{sample.reference}</dd></>}
        </dl>
        <div className="ballot-actions" role="group" aria-label={tr("你的判断", "Your rating")}>
          {(["PASS", "REJECT"] as const).map(v => <button key={v} type="button"
            aria-pressed={labels[sample.slot] === v}
            onClick={() => { if (touch()) setLabels(old => ({ ...old, [sample.slot]: v })); }}>
            {voteText(v)}
          </button>)}
        </div>
      </> : <span>{tr("两位初审者意见一致，可直接完成仲裁。", "Both reviewers agree. You can finalize without voting.")}</span>}
      <button type="button" disabled={count !== total} onClick={() => { if (touch()) setPhase("confirm"); }}>
        {tr("核对提交", "Review submission")}
      </button>
    </>}
    {packet && phase === "confirm" && <>
      <strong>{resolving ? tr("确认完成仲裁？", "Finalize adjudication?") : tr("确认提交初审？", "Submit your review?")}</strong>
      <span>{tr("通过", "Pass")} {Object.values(labels).filter(v => v === "PASS").length} · {tr("拒绝", "Reject")} {Object.values(labels).filter(v => v === "REJECT").length}</span>
      <span>{tr("提交后无法修改。", "You cannot edit after submission.")}</span>
      <div className="ballot-actions">
        <button type="button" onClick={() => { if (touch()) setPhase("editing"); }}>{tr("返回核对", "Go back")}</button>
        <button type="button" onClick={() => act(true)}>{tr("确认提交", "Confirm submission")}</button>
      </div>
    </>}
    {["editing", "confirm", "loading"].includes(phase) &&
      <button type="button" onClick={() => clear("idle")}>{tr("关闭并清空", "Close and clear")}</button>}
  </section>;
}
