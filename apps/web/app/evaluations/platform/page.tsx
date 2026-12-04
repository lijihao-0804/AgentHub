"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";

import { EmptyState, ErrorState, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  CalibrationRunSummary,
  EnvironmentProfileSummary,
  OnlinePolicySummary,
  ScoringRunSummary,
  listCalibrationRuns,
  listEnvironmentProfiles,
  listOnlinePolicies,
  listScoringRuns,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";

type Data = {
  calibration: CalibrationRunSummary[];
  online: OnlinePolicySummary[];
  environments: EnvironmentProfileSummary[];
};

export default function EvaluationPlatformPage() {
  const { workspaceId, accessToken, connected, sessionId } = useFrontendSession();
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [scoringRunId, setScoringRunId] = useState("");
  const [scoringRuns, setScoringRuns] = useState<ScoringRunSummary[] | null>(null);
  const [scoringError, setScoringError] = useState<ApiError | null>(null);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setData(null);
    setError(null);
    setScoringRuns(null);
    setScoringError(null);
  }, [sessionId]);

  useEffect(() => {
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    setError(null);
    const input = { workspaceId, accessToken };
    Promise.all([listCalibrationRuns(input), listOnlinePolicies(input), listEnvironmentProfiles(input)])
      .then(([calibration, online, environments]) => {
        if (activeSessionRef.current !== requestSessionId) return;
        setData({ calibration, online, environments });
      })
      .catch((caught) => {
        if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
      })
      .finally(() => {
        if (activeSessionRef.current === requestSessionId) setLoading(false);
      });
  }, [connected, workspaceId, accessToken, sessionId]);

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

  return (
    <div className="space-y-6">
      <header>
        <h1 className="text-xl font-semibold">Evaluation platform / 评测平台</h1>
        <p className="text-sm text-muted-foreground">
          Read-only view of calibration, online sampling and environment profiles.
        </p>
      </header>
      {loading && <LoadingState />}
      {error && <ErrorState code={error.code} message={error.message} />}
      {data && (
        <>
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
          <Panel title="Online policies / 在线策略">
            {data.online.length === 0 ? (
              <EmptyState title="No online policies" />
            ) : (
              <ul className="divide-y text-sm">
                {data.online.map((row) => (
                  <li key={row.id} className="flex justify-between py-2">
                    <span>{row.name}</span>
                    <span>{`${row.status} · ${row.sample_rate_bps}bps`}</span>
                  </li>
                ))}
              </ul>
            )}
          </Panel>
          <Panel title="Environment profiles / 环境档案">
            {data.environments.length === 0 ? (
              <EmptyState title="No environment profiles" />
            ) : (
              <ul className="divide-y text-sm">
                {data.environments.map((row) => (
                  <li key={row.id} className="flex justify-between py-2">
                    <span>{`${row.name} (${row.kind} ${row.version})`}</span>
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
