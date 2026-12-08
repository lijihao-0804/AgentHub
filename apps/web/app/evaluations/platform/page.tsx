"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { EmptyState, ErrorState, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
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
import { useFrontendSession } from "@/components/providers/session-provider";

type Data = {
  policies: ExecutionPolicyVersionOption[];
  profiles: EvaluationProfileVersionOption[];
  calibration: CalibrationRunSummary[];
  online: OnlinePolicySummary[];
  environments: EnvironmentProfileSummary[];
};

export default function EvaluationPlatformPage() {
  const { workspaceId, accessToken, connected, sessionId, permissions } = useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [policyName, setPolicyName] = useState("");
  const [policyMode, setPolicyMode] = useState("READ_ONLY");
  const [envName, setEnvName] = useState("");
  const [envKind, setEnvKind] = useState("SANDBOX");

  const [scoringRunId, setScoringRunId] = useState("");
  const [scoringRuns, setScoringRuns] = useState<ScoringRunSummary[] | null>(null);
  const [scoringError, setScoringError] = useState<ApiError | null>(null);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setData(null);
    setError(null);
    setActionError(null);
    setScoringRuns(null);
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
    setScoringError(null);
    try {
      setScoringRuns(await listScoringRuns({ workspaceId, accessToken }, scoringRunId.trim()));
    } catch (caught) {
      setScoringError(toApiError(caught, ""));
    }
  }

  if (!connected) {
    return <SessionRequired />;
  }

  const input = { workspaceId, accessToken };

  return (
    <div className="space-y-6">
      <header>
        <h1 className="text-xl font-semibold">Evaluation platform / 评测平台</h1>
        <p className="text-sm text-muted-foreground">
          Execution policies, scoring profiles, environments, online sampling and rescore history.
        </p>
      </header>
      {loading && !data && <LoadingState />}
      {error && <ErrorState code={error.code} message={error.message} />}
      {actionError && <ErrorState code={actionError.code} message={actionError.message} />}
      {data && (
        <>
          <Panel title="Execution policies / 执行策略">
            {canManage && (
              <form onSubmit={onCreatePolicy} className="flex gap-2 py-2">
                <input
                  className="flex-1 rounded border px-2 py-1 text-sm"
                  placeholder="Policy name"
                  value={policyName}
                  onChange={(event) => setPolicyName(event.target.value)}
                />
                <select
                  className="rounded border px-2 py-1 text-sm"
                  value={policyMode}
                  onChange={(event) => setPolicyMode(event.target.value)}
                >
                  <option value="READ_ONLY">READ_ONLY</option>
                  <option value="SANDBOX">SANDBOX</option>
                </select>
                <button
                  className="rounded border px-3 py-1 text-sm"
                  type="submit"
                  disabled={busyId !== null}
                >
                  Create
                </button>
              </form>
            )}
            {data.policies.length === 0 ? (
              <EmptyState title="No execution policies" />
            ) : (
              <ul className="divide-y text-sm">
                {data.policies.map((row) => (
                  <li key={row.id} className="flex items-center justify-between py-2">
                    <span>{`rev ${row.revision ?? 1} · ${row.mode ?? "READ_ONLY"}`}</span>
                    <span className="flex items-center gap-2">
                      <span>{row.status}</span>
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="rounded border px-2 py-0.5 text-xs"
                          disabled={busyId !== null}
                          onClick={() =>
                            void runAction(row.id, () => publishExecutionPolicy(input, row.id))
                          }
                        >
                          Publish
                        </button>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title="Evaluation profiles / 评分档案">
            {data.profiles.length === 0 ? (
              <EmptyState title="No evaluation profiles" />
            ) : (
              <ul className="divide-y text-sm">
                {data.profiles.map((row) => (
                  <li key={row.id} className="flex items-center justify-between py-2">
                    <span className="font-mono text-xs">{`${row.id.slice(0, 8)} · rev ${row.revision ?? 1}`}</span>
                    <span className="flex items-center gap-2">
                      <span>{row.status}</span>
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="rounded border px-2 py-0.5 text-xs"
                          disabled={busyId !== null}
                          onClick={() =>
                            void runAction(row.id, () => publishEvaluationProfile(input, row.id))
                          }
                        >
                          Publish
                        </button>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title="Environment profiles / 环境档案">
            {canManage && (
              <form onSubmit={onCreateEnvironment} className="flex gap-2 py-2">
                <input
                  className="flex-1 rounded border px-2 py-1 text-sm"
                  placeholder="Environment name"
                  value={envName}
                  onChange={(event) => setEnvName(event.target.value)}
                />
                <select
                  className="rounded border px-2 py-1 text-sm"
                  value={envKind}
                  onChange={(event) => setEnvKind(event.target.value)}
                >
                  <option value="SANDBOX">SANDBOX</option>
                  <option value="READ_ONLY_SNAPSHOT">READ_ONLY_SNAPSHOT</option>
                </select>
                <button
                  className="rounded border px-3 py-1 text-sm"
                  type="submit"
                  disabled={busyId !== null}
                >
                  Create
                </button>
              </form>
            )}
            {data.environments.length === 0 ? (
              <EmptyState title="No environment profiles" />
            ) : (
              <ul className="divide-y text-sm">
                {data.environments.map((row) => (
                  <li key={row.id} className="flex items-center justify-between py-2">
                    <span>{`${row.name} (${row.kind} ${row.version})`}</span>
                    <span className="flex items-center gap-2">
                      <span>{row.status}</span>
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="rounded border px-2 py-0.5 text-xs"
                          disabled={busyId !== null}
                          onClick={() =>
                            void runAction(row.id, () => publishEnvironmentProfile(input, row.id))
                          }
                        >
                          Publish
                        </button>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title="Online policies / 在线策略">
            {data.online.length === 0 ? (
              <EmptyState title="No online policies" />
            ) : (
              <ul className="divide-y text-sm">
                {data.online.map((row) => (
                  <li key={row.id} className="flex items-center justify-between py-2">
                    <span>{row.name}</span>
                    <span className="flex items-center gap-2">
                      <span>{`${row.status} · ${row.sample_rate_bps}bps`}</span>
                      {canManage && row.status === "DRAFT" && (
                        <button
                          type="button"
                          className="rounded border px-2 py-0.5 text-xs"
                          disabled={busyId !== null}
                          onClick={() =>
                            void runAction(row.id, () => publishOnlinePolicy(input, row.id))
                          }
                        >
                          Publish
                        </button>
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <Panel title="Calibration runs / 校准运行">
            {data.calibration.length === 0 ? (
              <EmptyState title="No calibration runs" />
            ) : (
              <ul className="divide-y text-sm">
                {data.calibration.map((row) => (
                  <li key={row.id} className="flex justify-between py-2">
                    <span className="font-mono text-xs">{row.id}</span>
                    <span>{row.status}</span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>
        </>
      )}
      <Panel title="Scoring runs / 重评分修订">
        <form onSubmit={loadScoringRuns} className="flex gap-2 py-2">
          <input
            className="flex-1 rounded border px-2 py-1 text-sm"
            placeholder="Experiment run id"
            value={scoringRunId}
            onChange={(event) => setScoringRunId(event.target.value)}
          />
          <button className="rounded border px-3 py-1 text-sm" type="submit">
            Load
          </button>
        </form>
        {scoringError && <ErrorState code={scoringError.code} message={scoringError.message} />}
        {scoringRuns && scoringRuns.length === 0 && <EmptyState title="No scoring runs" />}
        {scoringRuns && scoringRuns.length > 0 && (
          <ul className="divide-y text-sm">
            {scoringRuns.map((row) => (
              <li key={row.id} className="flex justify-between py-2">
                <span>{`rev ${row.revision} · ${row.method_version}`}</span>
                <span>{row.state}</span>
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
