"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { InlineConfirm } from "@/components/evaluation/hash-value";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import TechnicalDetails from "@/components/ui/technical-details";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  EvaluationDatasetItem,
  EvaluationDatasetVersionDetail,
  getDatasetVersion,
  publishDatasetVersion,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";

function inputSummary(item: EvaluationDatasetItem): string {
  const input = item.input ?? {};
  const values = Object.entries(input)
    .filter(([, value]) => typeof value === "string" || typeof value === "number")
    .slice(0, 3)
    .map(([key, value]) => `${key}: ${String(value)}`);
  return values.join(" · ") || "—";
}

export default function DatasetVersionDetailClient({
  datasetId,
  versionId,
}: {
  datasetId: string;
  versionId: string;
}) {
  const { t, formatDateTime, locale } = useI18n();
  const { workspaceId, accessToken, connected, sessionId, permissions } =
    useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const [version, setVersion] = useState<EvaluationDatasetVersionDetail | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const [showPublishConfirm, setShowPublishConfirm] = useState(false);
  const [strict, setStrict] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [publishError, setPublishError] = useState<ApiError | null>(null);
  const [publishedNotice, setPublishedNotice] = useState(false);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setVersion(null);
    setError(null);
    setLoading(false);
    setLoaded(false);
    setShowPublishConfirm(false);
    setStrict(false);
    setPublishing(false);
    setPublishError(null);
    setPublishedNotice(false);
  }, [sessionId, datasetId, versionId]);

  const input = { workspaceId, accessToken };

  const load = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    try {
      const nextVersion = await getDatasetVersion(input, datasetId, versionId);
      if (activeSessionRef.current !== requestSessionId) return;
      setVersion(nextVersion);
      setLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, datasetId, versionId, sessionId]);

  useEffect(() => {
    if (connected && !loaded) void load();
  }, [connected, loaded, load]);

  async function publish() {
    if (!canManage) return;
    setPublishError(null);
    const requestSessionId = sessionId;
    setPublishing(true);
    try {
      const next = await publishDatasetVersion(input, datasetId, versionId, strict);
      if (activeSessionRef.current !== requestSessionId) return;
      setVersion((current) => (current ? { ...current, ...next } : current));
      setShowPublishConfirm(false);
      setPublishedNotice(true);
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setPublishError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setPublishing(false);
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page evaluation-data-page">
        <header className="page-header">
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  const isPublished = version?.status === "PUBLISHED";

  return (
    <div className="page operations-page evaluation-data-page">
      <header className="page-header">
        <h1>
          {t("evaluation.datasets.version.title", {
            number: version?.version_number ?? "",
          })}{" "}
          {version && <StatusBadge status={version.status} />}
          {isPublished && <span className="immutable-tag">{t("evaluation.immutable")}</span>}
        </h1>
      </header>

      {error && (
        <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void load()} />
      )}
      {loading && !version && !error && <LoadingState />}
      {loaded && !version && !error && (
        <EmptyState title={t("evaluation.datasets.version.notFound")} hint={t("evaluation.datasets.version.notFoundHint")} />
      )}

      {version && (
        <>
          <Panel ariaLabel={t("evaluation.datasets.version.eyebrow")}>
            <div className="run-facts">
              <span>{t("evaluation.datasets.version.facts.status")}<strong><StatusBadge status={version.status} /></strong></span>
              <span>{t("evaluation.datasets.version.facts.schemaVersion")}<strong>{version.schema_version}</strong></span>
              <span>{t("evaluation.datasets.version.facts.itemCount")}<strong>{version.item_count ?? version.items.length}</strong></span>
              <span>{t("evaluation.datasets.version.facts.created")}<strong>{formatDateTime(version.created_at)}</strong></span>
              <span>
                {t("evaluation.datasets.version.facts.publishedAt")}
                <strong>{version.published_at ? formatDateTime(version.published_at) : "—"}</strong>
              </span>
            </div>
            <TechnicalDetails value={{ version_id: version.id, content_hash: version.content_hash }} />
            {canManage && !isPublished && !showPublishConfirm && (
              <div className="form-actions">
                <button type="button" className="button button-primary" onClick={() => setShowPublishConfirm(true)}>
                  {t("evaluation.datasets.version.publish")}
                </button>
              </div>
            )}
            {canManage && !isPublished && showPublishConfirm && (
              <div className="eval-form">
                <label className="rule-checkbox">
                  <input
                    type="checkbox"
                    checked={strict}
                    disabled={publishing}
                    aria-describedby="strict-family-hint"
                    onChange={(event) => setStrict(event.currentTarget.checked)}
                  />
                  {locale === "zh-CN" ? "严格家族检查" : "Strict family checks"}
                </label>
                <p id="strict-family-hint" className="state-hint">
                  {locale === "zh-CN"
                    ? "每条用例都须填写 family_id 和 source_group_id。同一家族、同一来源组或规范化后相同的提问不能跨集合。"
                    : "Every case must include family_id and source_group_id. Families, source groups and normalized prompts cannot span splits."}
                </p>
                <InlineConfirm
                  title={t("evaluation.datasets.version.publishConfirmTitle")}
                  text={t("evaluation.datasets.version.publishConfirmText")}
                  confirmLabel={t("evaluation.datasets.version.publish")}
                  pendingLabel={t("evaluation.datasets.version.publishing")}
                  cancelLabel={t("evaluation.datasets.version.cancel")}
                  onConfirm={() => void publish()}
                  onCancel={() => {
                    setShowPublishConfirm(false);
                    setStrict(false);
                    setPublishError(null);
                  }}
                  pending={publishing}
                />
              </div>
            )}
            <InlineError error={publishError} fallback={t("errors.requestFailed")} />
            {publishedNotice && <p className="inline-notice">{t("evaluation.datasets.version.publishedNotice")}</p>}
          </Panel>

          <Panel title={t("evaluation.datasets.version.itemsTitle")}>
            {version.items.length === 0 ? (
              <EmptyState title={t("evaluation.datasets.versions.empty")} />
            ) : (
              <div className="data-table">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">{t("evaluation.datasets.version.itemColumns.category")}</th>
                      <th scope="col">{t("evaluation.datasets.version.itemColumns.split")}</th>
                      <th scope="col">{t("evaluation.datasets.version.itemColumns.ordinal")}</th>
                      <th scope="col">{t("evaluation.datasets.version.itemColumns.caseKey")}</th>
                      <th scope="col">{t("evaluation.datasets.version.itemColumns.input")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {version.items
                      .slice()
                      .sort((a, b) => a.ordinal - b.ordinal)
                      .map((item) => {
                        const holdout = item.split === "HOLDOUT";
                        return (
                          <tr key={item.id} className={holdout ? "holdout-row" : undefined}>
                            <td data-label={t("evaluation.datasets.version.itemColumns.category")}>{item.category}</td>
                            <td data-label={t("evaluation.datasets.version.itemColumns.split")}>{item.split}</td>
                            <td data-label={t("evaluation.datasets.version.itemColumns.ordinal")}>{item.ordinal}</td>
                            <td data-label={t("evaluation.datasets.version.itemColumns.caseKey")}>
                              <code>{item.case_key}</code>
                            </td>
                            <td data-label={t("evaluation.datasets.version.itemColumns.input")}>
                              <span className="muted">{inputSummary(item)}</span>
                              {holdout ? (
                                <p className="state-hint">{t("evaluation.datasets.version.expectedHidden")}</p>
                              ) : (
                                <TechnicalDetails
                                  summary={t("evaluation.datasets.version.expectedTitle")}
                                  value={item.expected}
                                />
                              )}
                            </td>
                          </tr>
                        );
                      })}
                  </tbody>
                </table>
              </div>
            )}
            {/* Holdout note: the backend now redacts HOLDOUT `expected` payloads
                unless the caller holds evaluation_manage and asks explicitly;
                the empty payload and this row highlight are all a viewer sees. */}
          </Panel>
        </>
      )}
    </div>
  );
}
