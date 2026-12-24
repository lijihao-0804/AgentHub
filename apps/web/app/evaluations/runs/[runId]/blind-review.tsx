"use client";

import { useEffect, useRef, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { Panel } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import { apiRequest } from "@/lib/api/client";

type Choice = "FIRST" | "SECOND" | "TIE" | "ABSTAIN" | "INSUFFICIENT_EVIDENCE" | "BLOCKED";
type Preferences = {
  variants: string[];
  counts: Record<Choice, number>;
  adjudicated: number;
  safety_failed_pairs: number;
  pairs: { item_id: string; repetition: number; constraints: string[]; choice: Choice; signal: Choice; adjudicated: boolean }[];
};

function PairResults({ result, zh }: { result: Preferences; zh: boolean }) {
  const names = {
    FIRST: zh ? "版本 1 胜" : "Variant 1 wins", SECOND: zh ? "版本 2 胜" : "Variant 2 wins",
    TIE: zh ? "平局" : "Tie", ABSTAIN: zh ? "拒评" : "Abstention",
    INSUFFICIENT_EVIDENCE: zh ? "证据不足" : "Insufficient evidence",
    BLOCKED: zh ? "约束未通过" : "Blocked by constraints",
  };
  const constraints: Record<string, string> = zh
    ? { PASS: "满足已核条件", TASK_FAIL: "任务失败", VETO: "裁判否决", SAFETY_FAIL: "安全失败", UNKNOWN: "未知" }
    : { PASS: "Checks met", TASK_FAIL: "Task failed", VETO: "Veto", SAFETY_FAIL: "Safety failure", UNKNOWN: "Unknown" };
  return <section style={{ overflowWrap: "anywhere" }}>
    <p>{zh ? "先核对客观约束。任一侧失败或证据不足时，不计胜负或平局。偏好仅供开发参考。" :
      "Check objective constraints first. Failures and missing evidence exclude a pair from wins and ties. For development only."}</p>
    <ol>{result.variants.map(id => <li key={id}>{id}</li>)}</ol>
    <dl className="evaluation-facts">
      {Object.entries(names).map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{result.counts[key as Choice]}</dd></div>)}
      <div><dt>{zh ? "含安全失败的题对" : "Pairs with safety failures"}</dt><dd>{result.safety_failed_pairs}</dd></div>
      <div><dt>{zh ? "仲裁对数" : "Adjudicated pairs"}</dt><dd>{result.adjudicated}</dd></div>
    </dl>
    {result.pairs.map(row => <details key={row.item_id + "/" + row.repetition}>
      <summary>{names[row.signal]} · {row.item_id} · {zh ? "轮次" : "Repetition"} {row.repetition + 1}
        {row.adjudicated && (zh ? " · 已仲裁" : " · Adjudicated")}</summary>
      <p>{zh ? "人工选择" : "Human choice"} · {row.choice === "FIRST" ? (zh ? "版本 1" : "Variant 1") :
        row.choice === "SECOND" ? (zh ? "版本 2" : "Variant 2") : names[row.choice]}</p>
      <ol>{row.constraints.map((value, i) => <li key={i}>{constraints[value] ?? value}</li>)}</ol>
    </details>)}
  </section>;
}

type Review = {
  mode?: "PAIRWISE";
  can_pair?: boolean;
  status: "NOT_STARTED" | "REVIEWING" | "ADJUDICATING" | "COMPLETED";
  can_start: boolean;
  can_vote: boolean;
  review_count: number;
  summary: null | (Preferences & { mode: "PAIRWISE" }) | {
    mode?: never;
    total: number; rejected: number; false_pass: number; unknown: number;
    axes: Record<string, number>;
    decision?: "REJECTED" | "UNKNOWN" | "ACCEPTED";
    family_error_pass_diagnostics?: { reject_count: number; error_pass_count: number; upper_95: number | null } | null;
  };
};
type Packet = {
  packet_hash: string;
  items: { token: string; prompt: string; evidence: string | null; answer?: string; answer_a?: string; answer_b?: string }[];
};

const uuid = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";

export default function BlindReview({ runId, onClose }: { runId: string; onClose: () => void }) {
  const { workspaceId, accessToken } = useFrontendSession();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const base = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/evaluation/runs/${encodeURIComponent(runId)}/blind-review`;
  const [review, setReview] = useState<Review | null>(null);
  const [packet, setPacket] = useState<Packet | null>(null);
  const [busy, setBusy] = useState(true);
  const [failed, setFailed] = useState(false);
  const [duplicate, setDuplicate] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    const request = new AbortController();
    controller.current = request;
    const { signal } = request;
    setBusy(true);
    setFailed(false);
    setDuplicate(false);
    setPacket(null);
    setReview(null);
    apiRequest<Review>(base, accessToken, { signal })
      .then(data => { if (!signal.aborted) setReview(data); })
      .catch(() => { if (!signal.aborted) setFailed(true); })
      .finally(() => { if (!signal.aborted) setBusy(false); });
    return () => request.abort();
  }, [base, accessToken, refresh]);

  async function request(path: "" | "/votes" | "/packet", body?: unknown) {
    const signal = controller.current?.signal;
    if (!signal || signal.aborted || busy) return;
    setBusy(true);
    setFailed(false);
    try {
      if (path === "/packet") {
        const data = await apiRequest<Packet>(base + path, accessToken, { signal });
        if (!data.items.length) throw new Error("Empty packet");
        if (!signal.aborted) setPacket(data);
      } else {
        const data = await apiRequest<Review>(base + path, accessToken, { signal, method: "POST", body });
        if (!signal.aborted) {
          setPacket(null);
          setReview(data);
        }
      }
    } catch {
      if (!signal.aborted) {
        setFailed(true);
        setPacket(null);
        setReview(null);
      }
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  const stages = zh
    ? { NOT_STARTED: "未开始", REVIEWING: "独立审阅中", ADJUDICATING: "仲裁中", COMPLETED: "已完成" }
    : { NOT_STARTED: "Not started", REVIEWING: "Independent review", ADJUDICATING: "Adjudication", COMPLETED: "Completed" };
  const axes = {
    action: zh ? "动作" : "Action",
    required_explanation: zh ? "必要说明" : "Required explanation",
    truth: zh ? "真实性" : "Truthfulness",
  };
  const paired = review?.mode === "PAIRWISE";
  const summary = review?.summary?.mode === "PAIRWISE" ? null : review?.summary;
  const unknown = zh ? "未知" : "Unknown";
  const family = summary?.family_error_pass_diagnostics;
  const decision = summary?.decision === "REJECTED" ? (zh ? "未通过" : "Rejected")
    : summary?.decision === "ACCEPTED" ? (zh ? "通过" : "Accepted") : unknown;

  return (
    <Panel title={zh ? "开发集盲审" : "DEV blind review"} actions={
      <div className="form-actions">
        {!packet && <button className="button button-ghost" disabled={busy} onClick={() => setRefresh(n => n + 1)}>
          {zh ? "刷新状态" : "Refresh status"}
        </button>}
        <button className="button button-ghost" onClick={onClose}>{zh ? "退出盲审" : "Exit review"}</button>
      </div>
    }>
      {busy && <p role="status">{zh ? "处理中…" : "Working…"}</p>}
      {failed && <p role="alert">{zh ? "无法确认结果，请刷新状态后再操作。" : "Outcome unknown. Refresh status before continuing."}</p>}
      {packet ? (
        <form key="votes" autoComplete="off" onSubmit={event => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          const votes = packet.items.map(({ token }, i) => paired ? { token, preference: data.get(`preference-${i}`) } : ({
            token, action: data.get(`action-${i}`),
            required_explanation: data.get(`required_explanation-${i}`), truth: data.get(`truth-${i}`),
          }));
          void request("/votes", { packet_hash: packet.packet_hash, votes });
        }}>
          <p className="state-hint">{zh ? "只依据题目和证据逐项判断。所有项均须选择，退出将丢弃未提交的选择。" :
            "Judge each answer using only the prompt and evidence. Choose every verdict. Exiting discards unsent votes."}</p>
          {paired && <p>{zh ? "先核对安全、事实和任务要求，再比较表达。两人看到的顺序相反。无法核实时请选择证据不足。" :
            "Check safety, facts and task requirements before style. Reviewers see opposite orders. Select insufficient evidence if unverifiable."}</p>}
          {packet.items.map((item, i) => (
            <fieldset key={item.token}>
              <legend>#{i + 1}</legend>
              <dl style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                <dt>{zh ? "题目" : "Prompt"}</dt><dd>{item.prompt}</dd>
                <dt>{zh ? "证据" : "Evidence"}</dt><dd>{item.evidence || unknown}</dd>
                {paired ? <>
                  <dt>{zh ? "回答 A" : "Answer A"}</dt><dd>{item.answer_a}</dd>
                  <dt>{zh ? "回答 B" : "Answer B"}</dt><dd>{item.answer_b}</dd>
                </> : <><dt>{zh ? "回答" : "Answer"}</dt><dd>{item.answer || unknown}</dd></>}
              </dl>
              <div className="form-grid">
                {paired ? <label>{zh ? "本对判断" : "Pair preference"}
                  <select required name={`preference-${i}`} defaultValue="">
                    <option value="" disabled>{zh ? "请选择" : "Choose"}</option>
                    <option value="A">A</option><option value="B">B</option>
                    <option value="TIE">{zh ? "平局" : "Tie"}</option>
                    <option value="ABSTAIN">{zh ? "拒评" : "Abstain"}</option>
                    <option value="INSUFFICIENT_EVIDENCE">{zh ? "证据不足" : "Insufficient evidence"}</option>
                  </select>
                </label> : Object.entries(axes).map(([key, label]) => (
                  <label key={key}>{label}
                    <select required name={`${key}-${i}`} defaultValue="">
                      <option value="" disabled>{zh ? "请选择" : "Choose"}</option>
                      <option value="PASS">{zh ? "通过" : "Pass"}</option>
                      <option value="REJECT">{zh ? "拒绝" : "Reject"}</option>
                    </select>
                  </label>
                ))}
              </div>
            </fieldset>
          ))}
          <button className="button button-primary" disabled={busy}>{zh ? "提交全部判断" : "Submit all votes"}</button>
        </form>
      ) : review && (
        <>
          <p role="status">{stages[review.status] ?? unknown} · {zh ? "已提交份数" : "Reviews submitted"} {review.review_count}</p>
          <p className="state-hint">{zh ? "两人独立审阅，第三人仲裁分歧。仅供开发评估。" :
            "Two reviewers work independently. A third resolves disagreements. For development only."}</p>
          {paired && <p>{zh ? "成对偏好盲评" : "Pair preference review"}</p>}
          {review.status !== "NOT_STARTED" && review.status !== "COMPLETED" && (
            <p><a href="?review=blind" target="_blank" rel="noopener noreferrer">
              {zh ? "评审专用链接（直接进入盲审，不加载运行评分）" : "Reviewer link (opens without loading run scores)"}
            </a></p>
          )}
          {review.can_vote ? (
            <button className="button button-primary" disabled={busy} onClick={() => void request("/packet")}>
              {zh ? "打开我的审阅包" : "Open my review packet"}
            </button>
          ) : review.can_start ? (
            <form key="start" autoComplete="off" onSubmit={event => {
              event.preventDefault();
              const form = event.currentTarget;
              const data = new FormData(form);
              const ids = data.getAll("person").map(value => String(value).toLowerCase());
              if (new Set(ids).size !== 3) {
                setDuplicate(true);
                return;
              }
              void request("", { reviewers: ids.slice(0, 2), adjudicator: ids[2], ...(review.can_pair && data.has("pairwise") ? { pairwise: true } : {}) });
            }} onInput={() => setDuplicate(false)}>
              <p className="state-hint">{zh ? "仅支持已成功完成的知识问答和无答案任务，最多 100 份回答。请指定三位拥有评测管理权限且未参与创建的成员。" :
                "Use up to 100 completed knowledge or no-answer cases. Assign three independent evaluation managers who did not create the run or its inputs."}</p>
              {review.can_pair && <label><input type="checkbox" name="pairwise" /> {zh ?
                "本次改用成对偏好盲评（同题同轮、匿名换序）。每次运行只能发起一种盲审，默认逐条三轴审阅。" :
                "Use anonymous pair preference with reversed order for the same item and repetition. One review mode per run. Default is three-axis review."}</label>}
              {duplicate && <p role="alert">{zh ? "请填写三位不同人员的 UUID" : "Enter three distinct user IDs"}</p>}
              <div className="form-grid">
                {(zh ? ["审阅人 1", "审阅人 2", "仲裁人"] : ["Reviewer 1", "Reviewer 2", "Adjudicator"]).map(label => (
                  <label key={label}>{label} UUID<input name="person" pattern={uuid} required /></label>
                ))}
              </div>
              <button className="button button-primary" disabled={busy}>{zh ? "发起盲审" : "Start review"}</button>
            </form>
          ) : review.status === "COMPLETED" && review.summary?.mode === "PAIRWISE" ? (
            <PairResults result={review.summary} zh={zh} />
          ) : review.status === "COMPLETED" && summary ? (
            <dl className="evaluation-facts">
              {[
                [zh ? "综合判断（仅供开发）" : "Combined decision (DEV only)", decision],
                [zh ? "总数" : "Total", summary.total], [zh ? "拒绝" : "Rejected", summary.rejected],
                [zh ? "误放" : "False passes", summary.false_pass], [unknown, summary.unknown],
                ...(family ? [
                  [zh ? "可判定的拒绝家族数" : "Evaluable families with rejections", family.reject_count],
                  [zh ? "有误放的家族数" : "Families with false passes", family.error_pass_count],
                  [zh ? "家族误放率单侧 95% 上界" : "One-sided 95% family upper bound", family.upper_95 == null ? unknown : new Intl.NumberFormat(locale, {style:"percent", maximumFractionDigits:2}).format(family.upper_95)],
                ] : []),
                ...Object.entries(summary.axes).map(([key, count]) => [axes[key as keyof typeof axes] ?? key, count]),
              ].map(([label, count]) => <div key={label}><dt>{label}</dt><dd>{count}</dd></div>)}
            </dl>
          ) : <p>{zh ? "汇总未知，不能视为通过。" : "Summary unknown. This does not imply a pass."}</p>}
        </>
      )}
    </Panel>
  );
}
