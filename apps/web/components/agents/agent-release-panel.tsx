"use client";

import TechnicalDetails from "@/components/ui/technical-details";
import Link from "next/link";
import { useRef, useState, type FormEvent } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import { ErrorState, InlineError, LoadingState, Panel } from "@/components/ui/states";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { getAgentRelease, setAgentRelease, type AgentVersion } from "@/lib/api/agents";
import {
  getExperiment,
  getExperimentComparison,
  getExperimentRun,
  getReleaseGateDecision,
  listReleaseGatePolicies,
} from "@/lib/api/evaluation";

const COPY = {
  "zh-CN": {
    title: "版本生效门禁", disabled: "未启用，普通会话使用最新发布版本。",
    current: "当前生效版本", policy: "门禁策略", selectPolicy: "选择已有策略",
    enable: "启用并固定当前基线", history: "最近切换", rollback: "回切",
    run: "评测 Run ID", comparison: "配对比较 ID", check: "读取门禁判定",
    status: "门禁判定", baseline: "判定基线", candidate: "判定候选",
    mismatch: "该判定与当前基线或本 Agent 的候选版本不匹配。",
    reason: "切换原因", activate: "切换到候选", confirmed: "我确认变更普通会话使用的版本。",
    pending: "正在保存", selectEvidence: "输入正式评测记录中的 Run ID 和配对比较 ID。",
  },
  "en-US": {
    title: "Version release gate", disabled: "Disabled. Regular conversations use the latest publication.",
    current: "Active version", policy: "Gate policy", selectPolicy: "Select an existing policy",
    enable: "Enable and pin the current baseline", history: "Last change", rollback: "Roll back",
    run: "Evaluation run ID", comparison: "Paired comparison ID", check: "Read gate decision",
    status: "Gate decision", baseline: "Decision baseline", candidate: "Decision candidate",
    mismatch: "This decision does not match the active baseline and a candidate for this agent.",
    reason: "Reason for change", activate: "Activate candidate", confirmed: "I confirm changing the version for regular conversations.",
    pending: "Saving", selectEvidence: "Enter the run ID and paired comparison ID from the formal evaluation.",
  },
} as const;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export default function AgentReleasePanel({
  agentId, versions,
}: { agentId: string; versions: AgentVersion[] }) {
  const { locale, formatDateTime, t } = useI18n();
  const copy = COPY[locale];
  const { workspaceId, permissions } = useFrontendSession();
  const scope = `${workspaceId}:${agentId}`;
  const release = useWorkspaceData((auth) => getAgentRelease(auth, agentId), `release:${scope}`);
  const current = release.data?.active_version_id;
  const policy = release.data?.policy_id;
  const canManage = release.data?.can_manage === true
    && permissions?.includes("manage_release") === true;
  const policies = useWorkspaceData(listReleaseGatePolicies, `release-policies:${workspaceId}`, {
    enabled: release.loaded && (canManage || Boolean(policy)),
  });
  const mutation = useWorkspaceMutation(`release:${scope}`);
  const [selectedPolicy, setSelectedPolicy] = useState("");
  const [run, setRun] = useState("");
  const [comparison, setComparison] = useState("");
  const [lookup, setLookup] = useState<{ run: string; comparison: string } | null>(null);
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const lastOperation = useRef<{ key: string; id: string } | null>(null);
  const evidence = useWorkspaceData(async (auth) => {
    const { run, comparison } = lookup!;
    const [experimentRun, pair, decision] = await Promise.all([
      getExperimentRun(auth, run), getExperimentComparison(auth, run, comparison),
      getReleaseGateDecision(auth, run, comparison, policy!),
    ]);
    const experiment = await getExperiment(auth, experimentRun.experiment_id);
    return {
      run, comparison, policy, decision,
      baseline: experiment.variants.find((item) => item.id === pair.baseline_variant_id)?.agent_version_id,
      candidate: experiment.variants.find((item) => item.id === pair.candidate_variant_id)?.agent_version_id,
      completedHoldout: experimentRun.status === "SUCCEEDED" && experimentRun.split === "HOLDOUT"
        && experimentRun.purpose === "RELEASE_GATE" && experimentRun.holdout_exposure_index !== null,
    };
  }, `release-evidence:${scope}:${policy}:${lookup?.run}:${lookup?.comparison}`, {
    enabled: Boolean(policy && lookup),
  });
  const bound = evidence.data?.run === run.trim() && evidence.data?.comparison === comparison.trim()
    && evidence.data?.policy === policy ? evidence.data : null;
  const candidate = bound?.candidate;
  const matches = bound?.completedHoldout && bound.baseline === current && candidate !== current
    && versions.some((version) => version.id === candidate);
  const history = release.data?.last_transition;
  const canChange = canManage && confirmed && !mutation.pending && !release.loading && reason.trim();

  const versionLink = (id: string | null | undefined) => {
    const version = versions.find((item) => item.id === id);
    return version ? <Link href={`/agents/${agentId}/versions/${version.id}`}>v{version.version_number}</Link> : id ? t("common.unknown") : "—";
  };

  function readEvidence(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const next = { run: run.trim(), comparison: comparison.trim() };
    if (!UUID.test(next.run) || !UUID.test(next.comparison)) return;
    if (lookup?.run === next.run && lookup?.comparison === next.comparison) evidence.reload();
    else setLookup(next);
    setConfirmed(false);
  }

  function change(action: "activate" | "rollback") {
    if (!current || !canChange) return;
    const intent = { expected_active_version_id: current, reason: reason.trim() };
    const request = action === "activate" && matches && candidate && bound?.decision.status === "PASS"
      ? {
          ...intent,
          candidate_version_id: candidate,
          run_id: bound.run,
          comparison_id: bound.comparison,
          decision_id: bound.decision.id,
        }
      : null;
    if (action === "activate" && request === null) return;
    const key = JSON.stringify([action, request ?? intent]);
    const id = lastOperation.current?.key === key ? lastOperation.current.id : crypto.randomUUID();
    lastOperation.current = { key, id };
    void mutation.run(
      (auth) => setAgentRelease(auth, agentId, request
        ? { action: "activate", body: { ...request, operation_id: id } }
        : { action: "rollback", body: { ...intent, operation_id: id } }),
      () => {
        lastOperation.current = null;
        setReason("");
        setConfirmed(false);
        release.reload();
      },
    );
  }

  return (
    <Panel title={copy.title} ariaLabel={copy.title}>
      {release.loading && <LoadingState />}
      {release.error && <ErrorState code={release.error.code} message={release.error.message} onRetry={release.reload} />}
      {release.loaded && !policy && (
        <>
          <p>{copy.disabled}</p>
          {canManage && versions.length > 0 && (
            <div className="form-grid">
              <label>{copy.policy}
                <select value={selectedPolicy} onChange={(event) => setSelectedPolicy(event.target.value)}>
                  <option value="">{copy.selectPolicy}</option>
                  {policies.data?.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                </select>
              </label>
              <button type="button" className="button" disabled={!selectedPolicy || mutation.pending}
                onClick={() => void mutation.run(
                  (auth) => setAgentRelease(auth, agentId, { action: "enable", body: { policy_id: selectedPolicy } }),
                  release.reload,
                )}>{copy.enable}</button>
            </div>
          )}
        </>
      )}
      {policy && current && (
        <>
          <p>{copy.current} {versionLink(current)}</p>
          <p>{copy.policy} {policies.data?.find((item) => item.id === policy)?.name ?? t("common.unknown")}</p>
          {history && <div><p>{copy.history} · {versionLink(history.from_version_id)} → {versionLink(history.to_version_id)}
            {" · "}{formatDateTime(history.created_at)} · {history.reason}
          </p>
            <TechnicalDetails value={{ actor_user_id: history.actor_user_id, from_version_id: history.from_version_id, to_version_id: history.to_version_id }} />
          </div>}
          <TechnicalDetails value={{ policy_id: policy, current_version_id: current }} />
          <form className="form-grid" onSubmit={readEvidence}>
            <p>{copy.selectEvidence}</p>
            <label>{copy.run}<input value={run} onChange={(event) => { setRun(event.target.value); setConfirmed(false); }} /></label>
            <label>{copy.comparison}<input value={comparison}
              onChange={(event) => { setComparison(event.target.value); setConfirmed(false); }} /></label>
            <button className="button" disabled={evidence.loading || !UUID.test(run.trim()) || !UUID.test(comparison.trim())}>
              {copy.check}
            </button>
          </form>
          {bound && <>
            <p>{copy.status} <strong>{bound.decision.status}</strong> · {copy.baseline} {versionLink(bound.baseline)}
              {" · "}{copy.candidate} {versionLink(candidate)}</p>
            {!matches && <p role="status">{copy.mismatch}</p>}
          </>}
          {canManage && (matches && bound?.decision.status === "PASS" || history?.kind === "ACTIVATE") && (
            <div className="form-grid">
              <label>{copy.reason}<textarea value={reason} maxLength={1000}
                onChange={(event) => { setReason(event.target.value); setConfirmed(false); }} /></label>
              <label><input type="checkbox" checked={confirmed}
                onChange={(event) => setConfirmed(event.target.checked)} /> {copy.confirmed}</label>
              {matches && bound?.decision.status === "PASS" &&
                <button className="button" disabled={!canChange} onClick={() => change("activate")}>{copy.activate}</button>}
              {history?.kind === "ACTIVATE" &&
                <button className="button" disabled={!canChange} onClick={() => change("rollback")}>{copy.rollback} {versionLinkLabel(versions, history.from_version_id)}</button>}
            </div>
          )}
        </>
      )}
      {mutation.pending && <p role="status">{copy.pending}</p>}
      <InlineError error={mutation.error} />
      <InlineError error={evidence.error} />
      <InlineError error={policies.error} />
    </Panel>
  );
}

function versionLinkLabel(versions: AgentVersion[], versionId: string): string {
  const version = versions.find((item) => item.id === versionId);
  return version ? `v${version.version_number}` : "";
}
