"use client";

import { useEffect, useRef, useState } from "react";

import { Panel } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import {
  type EvaluationEvidenceRecordSummary,
  type EvidenceAssessmentSummary,
  type EvolutionProposalsPayload,
  getExperimentRunEvolutionProposals,
  listExperimentRunEvidence,
} from "@/lib/api/evaluation";

type TrialSummary = {
  trial_key?: string;
  agent_inference?: string;
  execution_status?: string;
  has_judge?: boolean;
  has_simulator?: boolean;
  verified?: boolean;
  record_count?: number;
};

export default function RunEvidenceTrail({
  runId,
  assessment,
  terminal,
}: {
  runId: string;
  assessment: EvidenceAssessmentSummary | null;
  terminal: boolean;
}) {
  const { locale, formatDateTime } = useI18n();
  const { workspaceId, accessToken, connected, sessionId } = useFrontendSession();
  const zh = locale === "zh-CN";

  const [records, setRecords] = useState<EvaluationEvidenceRecordSummary[] | null>(null);
  const [proposals, setProposals] = useState<EvolutionProposalsPayload["proposals"]>([]);
  const [kindFilter, setKindFilter] = useState<string>("ALL");
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  const kindLabel = (kind: string) => {
    const map: Record<string, [string, string]> = {
      ENVIRONMENT: ["环境绑定", "Environment"],
      MODEL_ATTEMPT: ["模型调用", "Model attempt"],
      KNOWLEDGE_FACT: ["知识检索", "Knowledge"],
      TOOL_DISPATCH: ["工具派发", "Tool dispatch"],
      APPROVAL_FACT: ["审批事实", "Approval"],
      BUSINESS_ASSERTION: ["业务断言", "Business check"],
    };
    const pair = map[kind];
    return pair ? (zh ? pair[0] : pair[1]) : kind;
  };

  useEffect(() => {
    setRecords(null);
    setProposals([]);
    setKindFilter("ALL");
  }, [sessionId, runId]);

  useEffect(() => {
    if (!connected || !terminal) return;
    const requestSessionId = sessionId;
    const input = { workspaceId, accessToken };
    listExperimentRunEvidence(input, runId)
      .then((rows) => {
        if (activeSessionRef.current === requestSessionId) setRecords(rows);
      })
      .catch(() => {
        if (activeSessionRef.current === requestSessionId) setRecords([]);
      });
    getExperimentRunEvolutionProposals(input, runId)
      .then((payload) => {
        if (activeSessionRef.current === requestSessionId) {
          setProposals(Array.isArray(payload.proposals) ? payload.proposals : []);
        }
      })
      .catch(() => {
        if (activeSessionRef.current === requestSessionId) setProposals([]);
      });
  }, [connected, terminal, runId, workspaceId, accessToken, sessionId]);

  if (!terminal) return null;

  const trials = Array.isArray(assessment?.dimensions?.per_trial)
    ? (assessment.dimensions.per_trial as TrialSummary[])
    : [];
  const allRecords = records ?? [];
  const kinds = Array.from(new Set(allRecords.map((r) => r.kind)));
  const visibleRecords =
    kindFilter === "ALL" ? allRecords : allRecords.filter((r) => r.kind === kindFilter);
  const hasProposals = (proposals?.length ?? 0) > 0;

  if (allRecords.length === 0 && trials.length === 0 && !hasProposals) return null;

  return (
    <>
      {(allRecords.length > 0 || trials.length > 0) && (
        <Panel title={zh ? "证据轨迹" : "Evidence trajectory"}>
          {trials.length > 0 && (
            <ul className="clean-list" style={{ marginBottom: allRecords.length > 0 ? "1rem" : 0 }}>
              {trials.map((trial, idx) => (
                <li key={trial.trial_key ?? idx} className="clean-row">
                  <div className="clean-row-main">
                    <span className="clean-row-title">
                      {zh ? `样本 #${idx + 1}` : `Trial #${idx + 1}`}
                    </span>
                    <span className="clean-row-meta">
                      {[
                        trial.agent_inference,
                        trial.has_judge ? "Judge" : null,
                        trial.has_simulator ? "Simulator" : null,
                        trial.record_count !== undefined
                          ? zh
                            ? `${trial.record_count} 条证据`
                            : `${trial.record_count} facts`
                          : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </span>
                  </div>
                  <div className="clean-row-actions">
                    <StatusBadge status={trial.verified ? "VERIFIED" : trial.execution_status ?? "INCOMPLETE"} />
                  </div>
                </li>
              ))}
            </ul>
          )}

          {kinds.length > 1 && (
            <div className="filter-pills" role="group" aria-label={zh ? "按类型筛选" : "Filter by kind"}>
              <button
                type="button"
                className={`filter-pill${kindFilter === "ALL" ? " is-active" : ""}`}
                onClick={() => setKindFilter("ALL")}
              >
                {zh ? `全部 (${allRecords.length})` : `All (${allRecords.length})`}
              </button>
              {kinds.map((kind) => (
                <button
                  key={kind}
                  type="button"
                  className={`filter-pill${kindFilter === kind ? " is-active" : ""}`}
                  onClick={() => setKindFilter(kind)}
                >
                  {kindLabel(kind)}
                </button>
              ))}
            </div>
          )}

          {visibleRecords.length > 0 && (
            <ol className="evidence-timeline">
              {visibleRecords.map((record) => (
                <li key={record.id} className="evidence-node" data-kind={record.kind}>
                  <div className="evidence-node-head">
                    <span className="evidence-node-title">
                      <span>{kindLabel(record.kind)}</span>
                      <StatusBadge status={record.status} />
                    </span>
                    <span className="clean-row-meta">{formatDateTime(record.recorded_at)}</span>
                  </div>
                  <div className="evidence-node-meta">
                    {[
                      record.source_service,
                      record.trust_domain,
                      record.payload_hash.slice(0, 10),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </div>
                </li>
              ))}
            </ol>
          )}
        </Panel>
      )}

      {hasProposals && (
        <Panel title={zh ? "改进建议" : "Evolution proposals"}>
          <ul className="clean-list">
            {proposals!.map((proposal, index) => (
              <li key={proposal.id ?? index} className="clean-row">
                <div className="clean-row-main">
                  <span className="clean-row-title">
                    {proposal.title ?? proposal.summary ?? proposal.category ?? `Proposal #${index + 1}`}
                  </span>
                  {(proposal.rationale || proposal.target) && (
                    <span className="clean-row-meta">
                      {[proposal.target, proposal.rationale].filter(Boolean).join(" · ")}
                    </span>
                  )}
                </div>
                {proposal.priority && <StatusBadge status={proposal.priority} />}
              </li>
            ))}
          </ul>
        </Panel>
      )}
    </>
  );
}
