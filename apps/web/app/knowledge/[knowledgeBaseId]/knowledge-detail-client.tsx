"use client";

import TechnicalDetails from "@/components/ui/technical-details";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { handleTabListKeyDown } from "@/components/ui/tab-keyboard";
import Breadcrumbs from "@/components/layout/breadcrumbs";
import SnapshotPreview from "@/components/knowledge/snapshot-preview";
import ChunkingSelect, { selectedChunking } from "@/components/knowledge/chunking-select";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { errorHintKey, type AuthInput } from "@/lib/api/client";
import { listAgents, type Agent } from "@/lib/api/agents";
import { getAgentKnowledgeBindings, type KnowledgeBindingMode } from "@/lib/api/agents";
import {
  createSnapshot,
  listDocumentRevisions,
  listDocuments,
  listKnowledgeBases,
  listSnapshots,
  retryDocumentIngestion,
  uploadDocument,
  uploadDocumentRevision,
  type DocumentRevisionStatus,
  type KnowledgeBase,
  type KnowledgeDocument,
  type KnowledgeSnapshot,
} from "@/lib/api/knowledge";
import { useI18n } from "@/i18n/provider";
import type { MessageKey } from "@/i18n/messages";

type Tab = "documents" | "snapshots";

/** Poll cadence while any document's ingestion is still in flight. */
const INGESTION_POLL_MS = 5000;
/** Revision ingestion statuses that mean "keep watching". */
const INGESTION_ACTIVE_STATUSES = new Set(["PENDING", "PROCESSING"]);

/**
 * Revision ingestion status is the knowledge domain's own state machine: its
 * PENDING means "waiting to be ingested", not the approval domain's 待审批.
 */
function ingestionStatusLabel(status: string, translate: (key: MessageKey) => string): string {
  const known: string[] = ["PENDING", "PROCESSING", "READY", "FAILED"];
  if (!known.includes(status)) return status;
  return translate(`knowledge.ingestionStatus.${status}` as MessageKey);
}

const INGESTION_STAGE_LABELS: Record<string, [string, string]> = {
  PARSING: ["解析文件", "Parsing file"],
  CHUNKING: ["切分文本", "Splitting text"],
  EMBEDDING: ["生成向量", "Generating embeddings"],
  INDEXING: ["建立索引", "Indexing"],
};

export default function KnowledgeBaseDetailClient({ knowledgeBaseId }: { knowledgeBaseId: string }) {
  const { t, locale, formatDateTime, formatNumber } = useI18n();
  const { connected, sessionId, workspaceId, permissions } = useFrontendSession();
  const canUpload = permissions?.includes("knowledge_create") === true;
  const canEdit = permissions?.includes("knowledge_edit") === true;
  const canSnapshot = permissions?.includes("knowledge_run") === true;

  const [tab, setTab] = useState<Tab>("documents");
  const [selectedDocumentId, setSelectedDocumentId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const revisionInputRef = useRef<HTMLInputElement | null>(null);

  // Resource identity includes both workspace and knowledge base, so a
  // workspace switch or a route change invalidates in-flight responses.
  const scope = `${workspaceId}:${knowledgeBaseId}`;

  const loadBases = useCallback((auth: AuthInput) => listKnowledgeBases(auth), []);
  const loadDocuments = useCallback(
    (auth: AuthInput) => listDocuments(auth, knowledgeBaseId),
    [knowledgeBaseId],
  );
  const loadSnapshots = useCallback(
    (auth: AuthInput) => listSnapshots(auth, knowledgeBaseId),
    [knowledgeBaseId],
  );
  const loadRevisions = useCallback(
    (auth: AuthInput) => listDocumentRevisions(auth, knowledgeBaseId, selectedDocumentId ?? ""),
    [knowledgeBaseId, selectedDocumentId],
  );

  const bases = useWorkspaceData<KnowledgeBase[]>(loadBases, `knowledge-bases:${workspaceId}`);
  const documents = useWorkspaceData<KnowledgeDocument[]>(loadDocuments, `kb-documents:${scope}`);
  const snapshots = useWorkspaceData<KnowledgeSnapshot[]>(loadSnapshots, `kb-snapshots:${scope}`);
  const loadUsage = useCallback(
    async (
      auth: AuthInput,
    ): Promise<Array<{ agent: Agent; mode: KnowledgeBindingMode; snapshotId: string | null }>> => {
      const agents = await listAgents(auth);
      const hits = await Promise.all(
        agents.map(async (agent) => {
          try {
            const bindings = await getAgentKnowledgeBindings(auth, agent.id);
            const binding = bindings.find((entry) => entry.knowledge_base_id === knowledgeBaseId);
            return binding ? { agent, mode: binding.binding_mode, snapshotId: binding.snapshot_id } : null;
          } catch {
            return null;
          }
        }),
      );
      return hits.filter(
        (
          hit,
        ): hit is { agent: Agent; mode: KnowledgeBindingMode; snapshotId: string | null } =>
          hit !== null,
      );
    },
    [knowledgeBaseId],
  );
  const usage = useWorkspaceData(loadUsage, `kb-used-by:${scope}`);
  const revisions = useWorkspaceData<DocumentRevisionStatus[]>(
    loadRevisions,
    `kb-revisions:${scope}:${selectedDocumentId ?? ""}`,
    { enabled: Boolean(selectedDocumentId) },
  );

  const documentMutation = useWorkspaceMutation(`kb-documents:${scope}`);
  const snapshotMutation = useWorkspaceMutation(`kb-snapshots:${scope}`);
  const retryMutation = useWorkspaceMutation(`kb-retry:${scope}`);

  useEffect(() => {
    setTab("documents");
    setSelectedDocumentId(null);
    setNotice(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
    if (revisionInputRef.current) revisionInputRef.current.value = "";
  }, [sessionId, knowledgeBaseId]);

  const base = (bases.data ?? []).find((item) => item.id === knowledgeBaseId) ?? null;
  const documentList = documents.data ?? [];
  const snapshotList = snapshots.data ?? [];
  const revisionList = revisions.data ?? [];
  const selectedDocument = documentList.find((item) => item.id === selectedDocumentId) ?? null;

  // Ingestion is asynchronous and can fail: while anything is in flight the
  // list refreshes itself, so "uploaded" is never the last thing the user
  // hears about their document.
  const ingestionInFlight = documentList.some((item) =>
    item.current_revision_status ? INGESTION_ACTIVE_STATUSES.has(item.current_revision_status) : false,
  );
  const reloadDocuments = documents.reload;
  const reloadRevisions = revisions.reload;
  const followDetails = tab === "documents" && selectedDocumentId !== null && (
    revisionList.some(({ revision }) => INGESTION_ACTIVE_STATUSES.has(revision.ingestion_status)) ||
    INGESTION_ACTIVE_STATUSES.has(selectedDocument?.current_revision_status ?? "") ||
    (revisions.loaded && Boolean(selectedDocument?.current_revision_id) &&
      !revisionList.some(({ revision }) => revision.id === selectedDocument?.current_revision_id))
  );
  useEffect(() => {
    if (!connected || (!ingestionInFlight && !followDetails)) return;
    const refresh = () => {
      if (document.hidden) return;
      if (ingestionInFlight && !documents.loading) reloadDocuments();
      if (followDetails && !revisions.loading) reloadRevisions();
    };
    const interval = window.setInterval(refresh, INGESTION_POLL_MS);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [connected, ingestionInFlight, followDetails, documents.loading, revisions.loading,
    reloadDocuments, reloadRevisions]);

  if (!connected) {
    return (
      <div className="page glass-build" data-build-area="knowledge">
        <header className="page-header">
          <h1>{t("knowledge.baseDetail")}</h1>
        </header>
        <SessionRequired contextKey="session.context.knowledge" />
      </div>
    );
  }

  async function retryIngestion(documentId: string) {
    setNotice(null);
    const result = await retryMutation.run((auth) =>
      retryDocumentIngestion(auth, knowledgeBaseId, documentId),
    );
    if (result) {
      setNotice(t("knowledge.retryAccepted"));
      reloadDocuments();
    }
  }

  async function submitUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const file = fileInputRef.current?.files?.[0];
    if (!file) return;
    setNotice(null);
    const strategy = selectedChunking(event.currentTarget);
    const result = await documentMutation.run((auth) => uploadDocument(auth, knowledgeBaseId, file, strategy));
    if (result) {
      if (fileInputRef.current) fileInputRef.current.value = "";
      setNotice(t("knowledge.uploadAccepted"));
      documents.reload();
    }
  }

  async function submitRevision(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const file = revisionInputRef.current?.files?.[0];
    if (!file || !selectedDocumentId) return;
    const documentId = selectedDocumentId;
    const strategy = selectedChunking(event.currentTarget);
    setNotice(null);
    const result = await documentMutation.run((auth) =>
      uploadDocumentRevision(auth, knowledgeBaseId, documentId, file, strategy),
    );
    if (result) {
      if (revisionInputRef.current) revisionInputRef.current.value = "";
      setNotice(t("knowledge.uploadAccepted"));
      documents.reload();
      revisions.reload();
    }
  }

  async function submitSnapshot() {
    setNotice(null);
    const result = await snapshotMutation.run((auth) => createSnapshot(auth, knowledgeBaseId));
    if (result) {
      setNotice(t("knowledge.snapshotCreated"));
      snapshots.reload();
    }
  }

  return (
    <div className="page glass-build" data-build-area="knowledge">
      <Breadcrumbs
        items={[
          { label: t("nav.knowledge"), href: "/knowledge" },
          { label: base?.name ?? t("knowledge.baseDetail") },
        ]}
      />
      <header className="page-header">
        <h1>{base?.name ?? t("knowledge.baseDetail")}</h1>
      </header>

      <div className="page-toolbar">
        {/* The playground preselects this KB from the query, so tuning starts
            in context instead of a hand-pasted UUID. */}
        <Link
          className="button button-ghost"
          href={`/knowledge/playground?knowledge_base_id=${encodeURIComponent(knowledgeBaseId)}`}
        >
          {t("knowledge.openPlayground")}
        </Link>
      </div>

      {notice && <p className="inline-notice">{notice}</p>}

      <div className="tab-strip build-tabs" role="tablist" aria-label={t("knowledge.sections")} onKeyDown={handleTabListKeyDown}>
        <button
          type="button"
          role="tab"
          id="knowledge-tab-documents"
          aria-controls="knowledge-tab-panel"
          tabIndex={tab === "documents" ? 0 : -1}
          aria-selected={tab === "documents"}
          className={tab === "documents" ? "button button-primary" : "button button-ghost"}
          onClick={() => setTab("documents")}
        >
          {t("knowledge.documents")}
        </button>
        <button
          type="button"
          role="tab"
          id="knowledge-tab-snapshots"
          aria-controls="knowledge-tab-panel"
          tabIndex={tab === "snapshots" ? 0 : -1}
          aria-selected={tab === "snapshots"}
          className={tab === "snapshots" ? "button button-primary" : "button button-ghost"}
          onClick={() => setTab("snapshots")}
        >
          {t("knowledge.snapshots")}
        </button>
      </div>

      <div className="build-knowledge-grid">
        <div id="knowledge-tab-panel" role="tabpanel" aria-labelledby={`knowledge-tab-${tab}`} tabIndex={0}>
          {tab === "documents" && (
            <>
              <Panel ariaLabel={t("knowledge.documents")} title={t("knowledge.documents")}>
                {canUpload && (
                  <form key={`${sessionId}:${scope}`} className="eval-form" onSubmit={submitUpload}>
                    <p className="eval-form-title">{t("knowledge.uploadDocument")}</p>
                    <label>
                      {t("knowledge.file")}
                      <input type="file" required accept=".pdf,.txt,.md,.csv,.tsv,.json" ref={fileInputRef} />
                    </label>
                    <p className="state-hint">{t("knowledge.uploadFormats")}</p>
                    <ChunkingSelect inherit baseStrategy={base?.chunking_strategy} />
                    <InlineError error={documentMutation.error} fallback={t("errors.requestFailed")} />
                    <div className="form-actions">
                      <button type="submit" className="button button-primary" disabled={documentMutation.pending}>
                        {t("knowledge.upload")}
                      </button>
                    </div>
                  </form>
                )}

                {documents.error && (
                  <ErrorState
                    code={documents.error.code}
                    message={documents.error.message || t("errors.loadDocuments")}
                    hint={errorHintKey(documents.error) ? t(errorHintKey(documents.error)!) : undefined}
                    onRetry={documents.reload}
                  />
                )}
                {documents.loading && !documents.error && <LoadingState />}
                {documents.loaded && !documents.error && documentList.length === 0 && (
                  <EmptyState title={t("knowledge.noDocuments")} hint={t("knowledge.noDocumentsHint")} />
                )}

                {documentList.length > 0 && (
                  <>
                    <InlineError error={retryMutation.error} fallback={t("errors.requestFailed")} />
                    <div className="data-table">
                      <table>
                        <thead>
                          <tr>
                            <th scope="col">{t("knowledge.documentName")}</th>
                            <th scope="col">{t("knowledge.ingestionStatusColumn")}</th>
                            <th scope="col">{t("common.created")}</th>
                            <th scope="col">{t("settings.models.actions")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {documentList.map((document) => (
                            <tr key={document.id}>
                              <td data-label={t("knowledge.documentName")}>{document.name}</td>
                              <td data-label={t("knowledge.ingestionStatusColumn")}>
                                {document.current_revision_status ? (
                                  <StatusBadge
                                    status={document.current_revision_status}
                                    label={ingestionStatusLabel(document.current_revision_status, t)}
                                  />
                                ) : (
                                  t("common.none")
                                )}
                              </td>
                              <td data-label={t("common.created")}>
                                {document.created_at ? formatDateTime(document.created_at) : t("common.none")}
                              </td>
                              <td data-label={t("settings.models.actions")}>
                                {canEdit && document.current_revision_status === "FAILED" && (
                                  <button
                                    type="button"
                                    className="button button-ghost"
                                    disabled={retryMutation.pending}
                                    onClick={() => void retryIngestion(document.id)}
                                  >
                                    {t("knowledge.retryIngestion")}
                                  </button>
                                )}
                                <button
                                  type="button"
                                  className="button button-ghost"
                                  onClick={() =>
                                    setSelectedDocumentId((current) =>
                                      current === document.id ? null : document.id,
                                    )
                                  }
                                >
                                  {selectedDocumentId === document.id
                                    ? t("knowledge.hideRevisions")
                                    : t("knowledge.viewRevisions")}
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </>
                )}
              </Panel>

              {selectedDocumentId && (
                <Panel
                  ariaLabel={t("knowledge.revisions")}
                  title={t("knowledge.revisions")}
                  eyebrow={selectedDocument?.name ?? ""}
                >
                  {canEdit && (
                    <form key={`${sessionId}:${scope}:${selectedDocumentId}`} className="eval-form" onSubmit={submitRevision}>
                      <p className="eval-form-title">{t("knowledge.uploadRevision")}</p>
                      <label>
                        {t("knowledge.file")}
                        <input type="file" required accept=".pdf,.txt,.md,.csv,.tsv,.json" ref={revisionInputRef} />
                      </label>
                      <p className="state-hint">{t("knowledge.uploadFormats")}</p>
                      <ChunkingSelect inherit baseStrategy={base?.chunking_strategy} />
                      <div className="form-actions">
                        <button type="submit" className="button button-primary" disabled={documentMutation.pending}>
                          {t("knowledge.upload")}
                        </button>
                      </div>
                    </form>
                  )}

                  {revisions.error && (
                    <ErrorState
                      code={revisions.error.code}
                      message={revisions.error.message || t("errors.loadRevisions")}
                      hint={errorHintKey(revisions.error) ? t(errorHintKey(revisions.error)!) : undefined}
                      onRetry={revisions.reload}
                    />
                  )}
                  {revisions.loading && !revisions.error && <LoadingState />}
                  {revisions.loaded && !revisions.error && revisionList.length === 0 && (
                    <EmptyState title={t("knowledge.noRevisions")} />
                  )}

                  {revisionList.length > 0 && (
                    <div className="data-table">
                      <table>
                        <thead>
                          <tr>
                            <th scope="col">{t("knowledge.revision")}</th>
                            <th scope="col">{t("knowledge.fileName")}</th>
                            <th scope="col">{t("knowledge.lifecycle")}</th>
                            <th scope="col">{t("knowledge.ingestion")}</th>
                            <th scope="col">{t("knowledge.stage")}</th>
                            <th scope="col">{t("common.created")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {revisionList.map((entry) => (
                            <tr key={entry.revision.id}>
                              <td data-label={t("knowledge.revision")}>#{entry.revision.revision_number}</td>
                              <td data-label={t("knowledge.fileName")}>
                                <code>{entry.revision.original_filename}</code>
                                {entry.revision.chunking_strategy && <small className="state-hint">{t(`knowledge.${entry.revision.chunking_strategy}`)}</small>}
                              </td>
                              <td data-label={t("knowledge.lifecycle")}>
                                <StatusBadge status={entry.revision.lifecycle_status} />
                              </td>
                              <td data-label={t("knowledge.ingestion")}>
                                <StatusBadge
                                  status={entry.revision.ingestion_status}
                                  label={ingestionStatusLabel(entry.revision.ingestion_status, t)}
                                />
                              </td>
                              <td data-label={t("knowledge.stage")}>
                                {entry.ingestion_job && (
                                  <>
                                    {INGESTION_STAGE_LABELS[entry.ingestion_job.stage]?.[locale === "zh-CN" ? 0 : 1] ?? t("common.unknown")}
                                    <TechnicalDetails value={{ stage: entry.ingestion_job.stage, last_error_code: entry.ingestion_job.last_error_code }} />
                                  </>
                                )}
                                {entry.ingestion_job?.safe_error_message && (
                                  <span className="state-hint">{entry.ingestion_job.safe_error_message}</span>
                                )}
                              </td>
                              <td data-label={t("common.created")}>
                                {formatDateTime(entry.revision.created_at)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Panel>
              )}
            </>
          )}

          {tab === "snapshots" && (
            <Panel
              ariaLabel={t("knowledge.snapshots")}
              title={t("knowledge.snapshots")}
              actions={canSnapshot && (
                <button
                  type="button"
                  className="button button-primary"
                  onClick={() => void submitSnapshot()}
                  disabled={snapshotMutation.pending}
                >
                  {t("knowledge.createSnapshot")}
                </button>
              )}
            >
              <p className="state-hint">{t("knowledge.snapshotNote")}</p>
              <InlineError error={snapshotMutation.error} fallback={t("errors.requestFailed")} />

              {snapshots.error && (
                <ErrorState
                  code={snapshots.error.code}
                  message={snapshots.error.message || t("errors.loadSnapshots")}
                  hint={errorHintKey(snapshots.error) ? t(errorHintKey(snapshots.error)!) : undefined}
                  onRetry={snapshots.reload}
                />
              )}
              {snapshots.loading && !snapshots.error && <LoadingState />}
              {snapshots.loaded && !snapshots.error && snapshotList.length === 0 && (
                <EmptyState title={t("knowledge.noSnapshots")} hint={t("knowledge.noSnapshotsHint")} />
              )}

              {snapshotList.length > 0 && (
                <div className="data-table">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">{t("common.technicalDetails")}</th>
                        <th scope="col">{t("knowledge.items")}</th>
                        <th scope="col">{t("knowledge.schemaVersion")}</th>
                        <th scope="col">{t("common.created")}</th>
                        <th scope="col">{t("settings.models.actions")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {snapshotList.map((snapshot) => (
                        <tr key={snapshot.id}>
                          <td data-label={t("common.technicalDetails")}>
                            <TechnicalDetails value={{ id: snapshot.id, content_hash: snapshot.content_hash }} />
                          </td>
                          <td data-label={t("knowledge.items")}>{formatNumber(snapshot.item_count)}</td>
                          <td data-label={t("knowledge.schemaVersion")}>{snapshot.snapshot_schema_version}</td>
                          <td data-label={t("common.created")}>{formatDateTime(snapshot.created_at)}</td>
                          <td data-label={t("settings.models.actions")}>
                            <Link
                              className="button button-ghost"
                              href={`/knowledge/playground?knowledge_base_id=${encodeURIComponent(knowledgeBaseId)}&snapshot_id=${encodeURIComponent(snapshot.id)}`}
                            >
                              {t("knowledge.testSnapshot")}
                            </Link>
                            <SnapshotPreview knowledgeBaseId={knowledgeBaseId} snapshotId={snapshot.id} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Panel>
          )}
        </div>
        {(usage.data ?? []).length > 0 && (
          <Panel ariaLabel={t("knowledge.usedByTitle")} title={t("knowledge.usedByTitle")}>
            <ul className="research-thread-cards">
              {(usage.data ?? []).map(({ agent, mode, snapshotId }) => (
                <li key={agent.id}>
                  <Link className="research-thread-card" href={`/agents/${encodeURIComponent(agent.id)}`}>
                    <span className="research-thread-card-title">{agent.name}</span>
                    <span className="research-thread-card-meta">
                      {mode === "PINNED"
                        ? t("agents.bindingModePinned")
                        : t("knowledge.usedByLatest")}
                    </span>
                  </Link>
                  {snapshotId && <TechnicalDetails value={{ snapshot_id: snapshotId }} />}
                </li>
              ))}
            </ul>
          </Panel>
        )}
      </div>
    </div>
  );
}
