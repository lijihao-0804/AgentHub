"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import ProfileBuilder from "@/components/evaluation/profile-builder";
import ScoringRunStatus from "@/components/evaluation/scoring-run-status";
import CalibrationImport from "@/components/evaluation/calibration-import";
import CalibrationDiagnostics from "@/components/evaluation/calibration-diagnostics";
import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import TechnicalDetails from "@/components/ui/technical-details";
import { useI18n } from "@/i18n/provider";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  CalibrationRunSummary,
  EnvironmentProfileSummary,
  EvaluationProfileVersionOption,
  ExecutionPolicyVersionOption,
  OnlinePolicySummary,
  ScoringRunSummary,
  createEnvironmentProfile,
  createExecutionPolicy,
  listCalibrationRuns,
  listEnvironmentProfiles,
  listEvaluationProfiles,
  listExecutionPolicyVersions,
  listOnlinePolicies,
  listScoringRuns,
  publishEnvironmentProfile,
  publishEvaluationProfile,
  publishExecutionPolicy,
  publishOnlinePolicy,
} from "@/lib/api/evaluation";

import OnlineInbox from "./online-inbox";
import OnlineCoverage from "./online-coverage";
import { canUseInbox } from "./online-inbox-api";

type Data = {
  policies: ExecutionPolicyVersionOption[];
  profiles: EvaluationProfileVersionOption[];
  calibration: CalibrationRunSummary[];
  online: OnlinePolicySummary[];
  environments: EnvironmentProfileSummary[];
};

export default function EvaluationPlatformPage() {
  const { workspaceId, userId, sessionId, connected } = useFrontendSession();
  // Discard the previous workspace's rows synchronously, including on A → B → A.
  return <PlatformContent key={JSON.stringify([workspaceId, userId, sessionId, connected])} />;
}

function PlatformContent() {
  const { locale, t } = useI18n();
  const { workspaceId, accessToken, connected, sessionId, permissions } = useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const canReadCoverage = permissions?.includes("workspace_read") &&
    (permissions.includes("evaluation_read") || canManage);
  const zh = locale === "zh-CN";

  const copy = zh
    ? {
        title: "策略与档案",
        policies: "执行策略",
        profiles: "评分档案",
        profile: "评分档案",
        environments: "环境档案",
        online: "在线采样",
        calibration: "校准记录",
        calibrationRecord: "校准记录",
        scoringRuns: "重评分记录",
        newPolicy: "策略名称",
        newEnv: "环境名称",
        runIdPlaceholder: "输入实验运行 ID",
        create: "新建",
        publish: "发布",
        load: "查询",
        empty: "暂无记录",
        modeReadOnly: "只读",
        modeSandbox: "沙箱",
        kindSnapshot: "只读快照",
      }
    : {
        title: "Policies & profiles",
        policies: "Execution policies",
        profiles: "Scoring profiles",
        profile: "Scoring profile",
        environments: "Environments",
        online: "Online sampling",
        calibration: "Calibration",
        calibrationRecord: "Calibration run",
        scoringRuns: "Re-scores",
        newPolicy: "Policy name",
        newEnv: "Environment name",
        runIdPlaceholder: "Experiment run ID",
        create: "Create",
        publish: "Publish",
        load: "Load",
        empty: "None yet",
        modeReadOnly: "Read-only",
        modeSandbox: "Sandbox",
        kindSnapshot: "Read-only snapshot",
      };

  const modeLabel = (mode?: string) => {
    if (mode === "READ_ONLY") return copy.modeReadOnly;
    if (mode === "SANDBOX") return copy.modeSandbox;
    return mode ?? copy.modeReadOnly;
  };

  const kindLabel = (kind: string) => {
    if (kind === "SANDBOX") return copy.modeSandbox;
    if (kind === "READ_ONLY_SNAPSHOT") return copy.kindSnapshot;
    return kind;
  };

  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [policyName, setPolicyName] = useState("");
  const [policyMode, setPolicyMode] = useState("READ_ONLY");
  const [envName, setEnvName] = useState("");
  const [envKind, setEnvKind] = useState("SANDBOX");

  const scoringRequest = useRef(0);
  const updateScoringRun = useCallback((next: ScoringRunSummary) => {
    setScoringRuns(rows => rows?.map(row => row.id === next.id ? next : row) ?? null);
  }, []);
  const [scoringRunId, setScoringRunId] = useState("");
  const [scoringRuns, setScoringRuns] = useState<ScoringRunSummary[] | null>(null);
  const [scoringError, setScoringError] = useState<ApiError | null>(null);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setData(null);
    setError(null);
    setActionError(null);
    scoringRequest.current += 1;
    setScoringRuns(null);
    setScoringRunId("");
    setScoringError(null);
  }, [sessionId]);

  const reload = useCallback(async () => {
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    setError(null);
    const input = { workspaceId, accessToken };
    try {
      const [policies, profiles, calibration, online, environments] = await Promise.all([
        listExecutionPolicyVersions(input),
        listEvaluationProfiles(input),
        listCalibrationRuns(input),
        listOnlinePolicies(input),
        listEnvironmentProfiles(input),
      ]);
      if (activeSessionRef.current !== requestSessionId) return;
      setData({ policies, profiles, calibration, online, environments });
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  async function runAction(key: string, fn: () => Promise<unknown>) {
    setActionError(null);
    setBusyId(key);
    try {
      await fn();
      await reload();
    } catch (caught) {
      setActionError(toApiError(caught, ""));
    } finally {
      setBusyId(null);
    }
  }

  async function onCreatePolicy(event: FormEvent) {
    event.preventDefault();
    if (!policyName.trim()) return;
    await runAction("create-policy", async () => {
      await createExecutionPolicy(
        { workspaceId, accessToken },
        { name: policyName.trim(), mode: policyMode },
      );
      setPolicyName("");
    });
  }

  async function onCreateEnvironment(event: FormEvent) {
    event.preventDefault();
    if (!envName.trim()) return;
    await runAction("create-env", async () => {
      await createEnvironmentProfile(
        { workspaceId, accessToken },
        { name: envName.trim(), kind: envKind, version: "v1" },
      );
      setEnvName("");
    });
  }

  async function loadScoringRuns(event: FormEvent) {
    event.preventDefault();
    if (!scoringRunId.trim()) return;
    const request = ++scoringRequest.current;
    setScoringError(null);
    setScoringRuns(null);
    try {
      const rows = await listScoringRuns({ workspaceId, accessToken }, scoringRunId.trim());
      if (request === scoringRequest.current) setScoringRuns(rows);
    } catch (caught) {
      if (request === scoringRequest.current) setScoringError(toApiError(caught, ""));
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page evaluation-data-page">
        <CatalogPageHeader title={copy.title} />
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  const input = { workspaceId, accessToken };

  return (
    <div className="page operations-page evaluation-data-page">
      <CatalogPageHeader title={copy.title} />
      {loading && !data && <LoadingState />}
      {error && <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void reload()} />}
      <InlineError error={actionError} fallback={t("errors.requestFailed")} />

      {data && (
        <>
          <Panel title={copy.policies}>
            {canManage && (
              <form onSubmit={onCreatePolicy} className="inline-form">
                <input
                  placeholder={copy.newPolicy}
                  value={policyName}
                  onChange={(event) => setPolicyName(event.target.value)}
                />
                <Select
                  value={policyMode}
                  onChange={setPolicyMode}
                  options={[
                    { value: "READ_ONLY", label: copy.modeReadOnly },
                    { value: "SANDBOX", label: copy.modeSandbox },
                  ]}
                />
                <button
                  className="button button-primary"
                  type="submit"
                  disabled={busyId !== null || !policyName.trim()}
                >
                  {copy.create}
                </button>
              </form>
            )}
            {data.policies.length === 0 ? (
              <EmptyState title={copy.empty} />
            ) : (
              <ul className="clean-list">
                {data.policies.map((row) => (
                  <li key={row.id} className="clean-row">
                    <div className="clean-row-main">
                      <span className="clean-row-title">{modeLabel(row.mode)}</span>
                      <span className="clean-row-meta">{`v${row.revision ?? 1}`}</span>
                      <TechnicalDetails value={{ policy_version_id: row.id }} />
                    </div>
                    <div className="clean-row-actions">
                      <StatusBadge status={row.status ?? "DRAFT"} />
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="button button-ghost button-sm"
                          disabled={busyId !== null}
                          onClick={() => void runAction(row.id, () => publishExecutionPolicy(input, row.id))}
                        >
                          {copy.publish}
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title={copy.profiles}>
            <ProfileBuilder {...input} zh={zh} canManage={canManage} onSaved={reload} />
            {data.profiles.length === 0 ? (
              <EmptyState title={copy.empty} />
            ) : (
              <ul className="clean-list">
                {data.profiles.map((row) => (
                  <li key={row.id} className="clean-row">
                    <div className="clean-row-main">
                      <span className="clean-row-title">{row.name ?? copy.profile}</span>
                      <span className="clean-row-meta">{`v${row.revision ?? 1}`}</span>
                      <TechnicalDetails value={{ profile_version_id: row.id }} />
                    </div>
                    <div className="clean-row-actions">
                      <StatusBadge status={row.status ?? "DRAFT"} />
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="button button-ghost button-sm"
                          disabled={busyId !== null}
                          onClick={() => void runAction(row.id, () => publishEvaluationProfile(input, row.id))}
                        >
                          {copy.publish}
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title={copy.environments}>
            {canManage && (
              <form onSubmit={onCreateEnvironment} className="inline-form">
                <input
                  placeholder={copy.newEnv}
                  value={envName}
                  onChange={(event) => setEnvName(event.target.value)}
                />
                <Select
                  value={envKind}
                  onChange={setEnvKind}
                  options={[
                    { value: "SANDBOX", label: copy.modeSandbox },
                    { value: "READ_ONLY_SNAPSHOT", label: copy.kindSnapshot },
                  ]}
                />
                <button
                  className="button button-primary"
                  type="submit"
                  disabled={busyId !== null || !envName.trim()}
                >
                  {copy.create}
                </button>
              </form>
            )}
            {data.environments.length === 0 ? (
              <EmptyState title={copy.empty} />
            ) : (
              <ul className="clean-list">
                {data.environments.map((row) => (
                  <li key={row.id} className="clean-row">
                    <div className="clean-row-main">
                      <span className="clean-row-title">{row.name}</span>
                      <span className="clean-row-meta">{`${kindLabel(row.kind)} · ${row.version}`}</span>
                    </div>
                    <div className="clean-row-actions">
                      <StatusBadge status={row.status} />
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="button button-ghost button-sm"
                          disabled={busyId !== null}
                          onClick={() => void runAction(row.id, () => publishEnvironmentProfile(input, row.id))}
                        >
                          {copy.publish}
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          {(data.online.length > 0 || canReadCoverage) && (
            <Panel title={copy.online}>
              {data.online.length > 0 && <ul className="clean-list">
                {data.online.map((row) => (
                  <li key={row.id} className="clean-row">
                    <div className="clean-row-main">
                      <span className="clean-row-title">{row.name}</span>
                      <span className="clean-row-meta">{`${(row.sample_rate_bps / 100).toFixed(row.sample_rate_bps % 100 === 0 ? 0 : 2)}%`}</span>
                    </div>
                    <div className="clean-row-actions">
                      <StatusBadge status={row.status} />
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="button button-ghost button-sm"
                          disabled={busyId !== null}
                          onClick={() => void runAction(row.id, () => publishOnlinePolicy(input, row.id))}
                        >
                          {copy.publish}
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ul>}
              {canReadCoverage && !loading && !error && !actionError && (
                <OnlineCoverage
                  key={JSON.stringify(permissions?.slice().sort())}
                  policies={data.online}
                />
              )}
            </Panel>
          )}

          {(canManage || data.calibration.length > 0) && (
            <Panel title={copy.calibration}>
              {canManage && <CalibrationImport onCreated={reload} />}
              <ul className="clean-list">
                {data.calibration.map((row, index) => (
                  <li key={row.id} className="clean-row">
                    <div className="clean-row-main">
                      <span className="clean-row-title">{copy.calibrationRecord} {index + 1}</span>
                      <TechnicalDetails value={{ calibration_run_id: row.id }} />
                      {canManage && (row.status === "LABELING" ? row.blind_packet_available === true : row.report_hash) && (
                        <CalibrationDiagnostics
                          key={`${workspaceId}:${sessionId}:${row.report_hash ?? row.status}`}
                          runId={row.id}
                          labeling={row.status === "LABELING"}
                          onResolved={reload}
                        />
                      )}
                    </div>
                    <StatusBadge status={row.status} />
                  </li>
                ))}
              </ul>
            </Panel>
          )}
        </>
      )}

      {canUseInbox(permissions) && <OnlineInbox key={`${workspaceId}:${sessionId}`} />}

      <Panel title={copy.scoringRuns}>
        <form onSubmit={loadScoringRuns} className="inline-form">
          <input
            placeholder={copy.runIdPlaceholder}
            value={scoringRunId}
            onChange={(event) => setScoringRunId(event.target.value)}
          />
          <button className="button button-ghost" type="submit" disabled={!scoringRunId.trim()}>
            {copy.load}
          </button>
        </form>
        <InlineError error={scoringError} fallback={t("errors.requestFailed")} />
        {scoringRuns && scoringRuns.length === 0 && <EmptyState title={copy.empty} />}
        {scoringRuns && scoringRuns.length > 0 && (
          <ul className="clean-list">
            {scoringRuns.map((row) => (
              <li key={row.id} className="clean-row">
                <div className="clean-row-main">
                  <span className="clean-row-title">{`v${row.revision}`}</span>
                  <span className="clean-row-meta">{row.method_version}</span>
                </div>
                <ScoringRunStatus run={row} onChange={updateScoringRun} />
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
