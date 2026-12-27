"use client";
import Link from "next/link";
import { useCallback, useState } from "react";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import TechnicalDetails from "@/components/ui/technical-details";
import { TechnicalCopyButton } from "@/components/ui/technical-value";
import { EmptyState, ErrorState, LoadingState, Panel } from "@/components/ui/states";
import { apiRequest, type AuthInput } from "@/lib/api/client";

type Ref = { snapshot_id: string; knowledge_base_id: string; document_revision_id: string; chunk_id: string };
type Tools = { events: { sequence: number; type: string; payload: Record<string, unknown> }[]; evidence_refs: Ref[]; citation_refs?: (Ref & { handle: string })[]; content_allowed: boolean; truncated: boolean };
function base(auth: AuthInput, runId: string) { return `/api/v1/workspaces/${encodeURIComponent(auth.workspaceId)}/runs/${encodeURIComponent(runId)}`; }

type ToolEvent = Tools["events"][number];

function eventKind(event: ToolEvent): "requested" | "started" | "completed" | "failed" {
  const kind = event.type.split(".")[1];
  return kind === "completed" || kind === "failed" || kind === "started" ? kind : "requested";
}

function eventTime(event: ToolEvent): string | null {
  const value = event.payload.occurred_at ?? event.payload.recorded_at ?? event.payload.at;
  return typeof value === "string" ? value : null;
}

/**
 * One recorded tool event, collapsed to a single summary row: tool name,
 * lifecycle stage, duration, error code. Detail (argument shape, raw
 * status) lives in an expandable <details> — it is debug information,
 * not something the reader needs to see for every call.
 */
function ToolEventRow({ event }: { event: ToolEvent }) {
  const { t, formatDateTime, formatDurationMs, errorText } = useI18n();
  const kind = eventKind(event);
  const failed = kind === "failed" || typeof event.payload.error_code === "string";
  const tool = String(event.payload.tool_identity ?? "");
  const time = eventTime(event);
  const summary = typeof event.payload.arguments_summary === "string" ? event.payload.arguments_summary : null;
  const code = typeof event.payload.error_code === "string" ? event.payload.error_code : null;
  const diagnostics = {
    ...(summary ? { arguments_summary: summary } : {}),
    ...(typeof event.payload.status === "string" ? { status: event.payload.status } : {}),
    ...(code ? { error_code: code } : {}),
  };

  return (
    <details className={`tool-event-row${failed ? " tool-event-row-failed" : ""}`}>
      <summary>
        <span className={`tool-event-dot tool-event-dot-${kind}`} aria-hidden="true" />
        <span className="tool-event-name">{tool || t("nav.tools")}</span>
        <span className="tool-event-kind">{t(`runEvidence.events.${kind}`)}</span>
        {typeof event.payload.duration_ms === "number" && (
          <span className="tool-event-meta">{formatDurationMs(event.payload.duration_ms)}</span>
        )}
        {code && <span className="tool-event-error">{errorText(code, t("runEvidence.events.failed"))}</span>}
        {time && <span className="tool-event-meta tool-event-time">{formatDateTime(time)}</span>}
      </summary>
      {Object.keys(diagnostics).length > 0 && (
        <div className="tool-event-detail">
          <dl className="key-values">
            {Object.entries(diagnostics).map(([key, value]) => (
              <div className="key-value-row" key={key}><dt>{key}</dt><dd><code>{value}</code></dd></div>
            ))}
          </dl>
          <TechnicalCopyButton value={JSON.stringify(diagnostics, null, 2)} label={t("common.technicalDetails")} />
        </div>
      )}
    </details>
  );
}

export default function ToolEvidencePanel({ runId }: { runId: string }) {
  const { sessionId } = useFrontendSession();
  return <Body key={`${sessionId}:${runId}`} runId={runId} />;
}
function Body({ runId }: { runId: string }) {
  const { t } = useI18n();
  const load = useCallback((auth: AuthInput) => apiRequest<Tools>(`${base(auth, runId)}/tools?include_citations=true`, auth.accessToken, { signal: auth.signal }), [runId]);
  const tools = useWorkspaceData(load, `tools:${runId}`);
  const [selected, setSelected] = useState<Ref | null>(null);
  const events = tools.data?.events ?? [];
  const citations = tools.data?.citation_refs ?? [];
  return <Panel title={t("runEvidence.title")}>
    {tools.loading && <LoadingState label={t("common.loading")} />}
    {tools.error && <ErrorState code={tools.error.code} message={tools.error.message} onRetry={tools.reload} />}
    {tools.loaded && !events.length && !citations.length && <EmptyState title={t("runEvidence.empty")} />}
    {events.length > 0 && (
      <div className="tool-event-list">
        {events.map((event) => <ToolEventRow key={event.sequence} event={event} />)}
      </div>
    )}
    {tools.data?.truncated && <p className="state-hint">{t("runEvidence.truncated")}</p>}
    {citations.length > 0 && <>
      <h3>{t("runEvidence.citations")}</h3>
      <ul>
        {citations.map(ref => <li key={ref.handle}>
          <span>{ref.handle} · </span>
          <Link href={`/knowledge/playground?knowledge_base_id=${encodeURIComponent(ref.knowledge_base_id)}&snapshot_id=${encodeURIComponent(ref.snapshot_id)}`}>{t("runEvidence.inspectSnapshot")}</Link>
          <TechnicalDetails value={{ chunk_id: ref.chunk_id, snapshot_id: ref.snapshot_id }} />
        </li>)}
      </ul>
    </>}
    {tools.data?.evidence_refs.length ? (
      <>
        <h3>{t("runEvidence.evidence")}</h3>
        <div className="tool-event-list">
          {tools.data.evidence_refs.map((ref, index) => (
            <div key={`${ref.snapshot_id}:${ref.chunk_id}`} className="tool-event-row tool-evidence-row">
              <span>{t("runEvidence.evidence")} {index + 1}</span>
              <TechnicalDetails value={{ chunk_id: ref.chunk_id, snapshot_id: ref.snapshot_id }} />
              <button
                type="button"
                className="button button-ghost"
                disabled={!tools.data?.content_allowed}
                title={tools.data?.content_allowed ? undefined : t("runEvidence.permission")}
                onClick={() => setSelected(ref)}
              >
                {t("runEvidence.open")}
              </button>
            </div>
          ))}
        </div>
      </>
    ) : null}
    {selected && <EvidenceExcerpt key={`${selected.snapshot_id}:${selected.chunk_id}`} runId={runId} selected={selected} />}
  </Panel>;
}

function EvidenceExcerpt({ runId, selected }: { runId: string; selected: Ref }) {
  const { t } = useI18n();
  const evidence = useWorkspaceData((auth) => apiRequest<{ text: string; truncated: boolean }>(`${base(auth, runId)}/evidence/${encodeURIComponent(selected.snapshot_id)}/${encodeURIComponent(selected.chunk_id)}`, auth.accessToken, { signal: auth.signal }), `evidence:${runId}:${selected.snapshot_id}:${selected.chunk_id}`);
  return <>
    {evidence.loading && <LoadingState label={t("common.loading")} />}
    {evidence.error && <ErrorState code={evidence.error.code} message={evidence.error.message} onRetry={evidence.reload} />}
    {evidence.data && <><pre style={{ whiteSpace: "pre-wrap" }}>{evidence.data.text}</pre>{evidence.data.truncated && <p>{t("runEvidence.excerpt")}</p>}</>}
  </>;
}
