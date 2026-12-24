"use client";

import { useEffect, useState } from "react";
import { useI18n } from "@/i18n/provider";
import { getExperimentRunCaseEvidence } from "@/lib/api/evaluation";
import { describeCost, describeTaskSuccess, normalizeCaseEvidence, type ExperimentRunCaseEvidence } from "@/lib/case-evidence-view";
import { firstVisibleDifference, type PairedCase, type TrialPair } from "@/lib/evaluation-results";
import CaseEvidenceDetails from "./case-evidence-details";

type Props = {
  input: { workspaceId: string; accessToken: string };
  runId: string;
  row: PairedCase;
  trials: Map<number, TrialPair>;
};

export default function PairedEvidence({ input, runId, row, trials }: Props) {
  const zh = useI18n().locale === "zh-CN";
  const rounds = Array.from({ length: row.planned_repetitions }, (_, i) => i);
  const [selected, setSelected] = useState(() => rounds.find(i => {
    const pair = trials.get(i);
    const a = pair?.baseline?.score;
    const b = pair?.candidate?.score;
    if (a == null || b == null) return row.delta == null;
    return row.delta != null && (b - a) * row.delta > 0;
  }) ?? 0);
  return <>
    <label>{zh ? "轮次（基线 → 候选）" : "Trial (baseline → candidate)"}{" "}
      <select value={selected} onChange={e => setSelected(Number(e.target.value))}>
        {rounds.map(i => <option key={i} value={i}>
          {i + 1} · {trials.get(i)?.baseline?.score ?? "—"} → {trials.get(i)?.candidate?.score ?? "—"}
        </option>)}
      </select>
    </label>
    <Evidence key={selected} input={input} runId={runId} row={row} pair={trials.get(selected)} />
  </>;
}

const fields = {
  step_type: ["步骤类型", "step type"], tool_name: ["工具", "tool"],
  policy_decision: ["策略决定", "policy decision"], arguments_hash: ["参数摘要", "argument digest"],
  status: ["状态", "status"], error_code: ["错误码", "error code"], coverage: ["记录长度", "record coverage"],
};

function Evidence({ input, runId, row, pair }: Omit<Props, "trials"> & { pair?: TrialPair }) {
  const { locale, statusLabel } = useI18n();
  const zh = locale === "zh-CN";
  const [data, setData] = useState<(ExperimentRunCaseEvidence | null)[] | null>(null);
  const [attempt, retry] = useState(0);
  const { workspaceId, accessToken } = input;
  useEffect(() => {
    let active = true;
    setData(null);
    Promise.all([pair?.baseline, pair?.candidate].map(async trial => {
      if (!trial) return null;
      try {
        const payload = await getExperimentRunCaseEvidence({ workspaceId, accessToken }, runId, trial.id);
        const evidence = normalizeCaseEvidence(payload);
        return evidence.case_id === trial.id && evidence.case_key === row.case_key ? evidence : null;
      } catch { return null; }
    })).then(result => { if (active) setData(result); });
    return () => { active = false; };
  }, [workspaceId, accessToken, runId, row, pair, attempt]);

  if (!data) return <p role="status">{zh ? "正在读取证据…" : "Loading evidence…"}</p>;
  const sides = [pair?.baseline, pair?.candidate];
  const diff = data[0] && data[1] ? firstVisibleDifference(data[0].steps, data[1].steps) : null;
  return <>
    <p className="state-hint">
      {diff ? (zh ? `首处可见差异在第 ${diff.position} 条记录（${fields[diff.field][0]}）。` :
        `First visible difference at record ${diff.position} (${fields[diff.field][1]}). `) :
        (zh ? "现有步骤记录无法定位分歧。" : "No difference located in available steps. ")}
      {zh ? "步骤差异和失败标签仅供排查，不能确定原因。" : "Step differences and failure labels are clues only. They do not establish cause."}
    </p>
    {sides.some((trial, i) => trial && !data[i]) && <p role="alert">
      {zh ? "部分证据无法核验。" : "Some evidence could not be verified."}
      <button type="button" onClick={() => retry(n => n + 1)}>{zh ? "重试" : "Retry"}</button>
    </p>}
    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 21rem), 1fr))", gap: "var(--space-3)" }}>
      {sides.map((trial, i) => {
        const evidence = data[i];
        const cost = describeCost(trial?.cost_amount, trial?.cost_currency);
        const task = describeTaskSuccess(evidence?.task_success);
        const step = diff && evidence?.steps[diff.position - 1];
        return <section key={i} style={{ minWidth: 0 }}>
          <strong>{(zh ? ["基线", "候选"] : ["Baseline", "Candidate"])[i]}</strong>
          {!trial ? <p>{zh ? "无该轮记录" : "No trial record"}</p> : <>
            <p>{statusLabel(trial.status)} · {zh ? "任务结果" : "Task score"}{" "}
              {evidence ? (task.status === "AVAILABLE" ? task.value ?? "—" : task.status) : trial.score ?? "—"}</p>
            <p>{zh ? "估算费用" : "Estimated cost"} {cost.text} {cost.currency}</p>
            {evidence && <>
              {step && diff && <p>{zh ? "差异记录" : "Differing record"} {diff.position} · {step.step_type}{" "}
                {diff.field !== "coverage" && diff.field !== "arguments_hash" && diff.field !== "step_type" &&
                  (step[diff.field] ?? "—")}</p>}
              {evidence.failure_labels.map(({ code, step_orders }, j) =>
                <p key={j}>{code} {step_orders.map(n => `#${n}`).join(", ")}</p>)}
              <details>
                <summary>{zh ? "查看证据" : "Open evidence"}</summary>
                <CaseEvidenceDetails evidence={evidence} caseResult={trial} />
              </details>
            </>}
          </>}
        </section>;
      })}
    </div>
  </>;
}
