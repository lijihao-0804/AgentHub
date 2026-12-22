"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { EmptyState, ErrorState, LoadingState, SessionRequired } from "@/components/ui/states";
import { useI18n } from "@/i18n/provider";
import { apiRequest, toApiError } from "@/lib/api/client";
import { initialFilters, intents, interviewModes, loadVoiceReport, statuses, windows, type VoiceReport } from "@/lib/voice-evaluation";
import Results from "./results";
import css from "./voice.module.css";

export default function VoicePage() {
  const { sessionId, workspaceId, connected, accessToken } = useFrontendSession();
  const { t } = useI18n();
  return (
    <div className="page operations-page operations-evaluations">
      {connected ? (
        <Dashboard key={JSON.stringify([sessionId, workspaceId])} workspace={workspaceId} token={accessToken} />
      ) : (
        <>
          <CatalogPageHeader title={t("evaluation.voice.title")} />
          <SessionRequired contextKey="session.context.evaluations" />
        </>
      )}
    </div>
  );
}

function Dashboard({ workspace, token }: { workspace: string; token: string }) {
  const { t } = useI18n();
  const [filters, setFilters] = useState(initialFilters);
  const [revision, setRevision] = useState(0);
  const [versions, setVersions] = useState<string[]>([]);
  const [result, setResult] = useState<{ data?: VoiceReport; error?: string }>({});
  const refresh = () => {
    setResult({});
    setRevision(r => r + 1);
  };

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function load() {
      try {
        const data = await loadVoiceReport(
          (path, signal) => apiRequest<VoiceReport>(path, token, { signal }),
          workspace, filters, signal,
        );
        if (!data || signal.aborted) return;
        setVersions(previous => [...new Set([...previous, ...data.versions])]);
        setResult({ data });
      } catch (error) {
        if (!signal.aborted) {
          setVersions(filters.agent_version_id ? [filters.agent_version_id] : []);
          setResult({ error: toApiError(error, "").code || "REQUEST_FAILED" });
        }
      }
    }
    void load();
    return () => controller.abort();
  }, [workspace, token, filters, revision]);

  const { data, error } = result;
  function select(key: keyof typeof filters, label: string, options: { value: string; label: string }[]) {
    return (
      <div>
        <span>{label}</span>
        <Select value={filters[key]} ariaLabel={label} options={options} onChange={value => {
          if (value === filters[key]) return;
          setResult({});
          setFilters({ ...filters, [key]: value });
        }} />
      </div>
    );
  }

  return (
    <>
      <CatalogPageHeader title={t("evaluation.voice.title")} actions={
        <>
          <Link className="button button-ghost" href="/evaluations">{t("evaluation.overview.title")}</Link>
          <button className="button button-ghost" onClick={refresh}>{t("common.refresh")}</button>
        </>
      } />
      <div className={css.filters}>
        {select("hours", t("evaluation.voice.hours"), windows.map(value => ({
          value, label: t(`evaluation.voice.h${value}`),
        })))}
        {select("agent_version_id", t("evaluation.voice.version"), [
          { value: "", label: t("evaluation.voice.versions") },
          ...versions.map(value => ({ value, label: value })),
        ])}
        {select("interview_mode", t("evaluation.voice.mode"), [
          { value: "", label: t("evaluation.voice.modes") },
          ...interviewModes.map(value => ({ value, label: t(`evaluation.voice.${value}`) })),
        ])}
        {select("intent", t("evaluation.voice.intent"), [
          { value: "", label: t("evaluation.voice.intents") },
          ...intents.map(value => ({ value, label: t(`evaluation.voice.${value}`) })),
        ])}
        {select("status", t("evaluation.voice.status"), [
          { value: "", label: t("evaluation.voice.statuses") },
          ...statuses.map(value => ({ value, label: t(`evaluation.voice.${value}`) })),
        ])}
        <button className="button button-ghost" onClick={() => {
          setFilters(initialFilters);
          refresh();
        }}>{t("evaluation.voice.reset")}</button>
      </div>
      {data?.limited && <strong role="status">{t("evaluation.voice.limited")}</strong>}
      {error ? <ErrorState code={error} message={t("errors.loadEvaluation")} onRetry={refresh} />
        : !data ? <LoadingState />
        : data.total === 0 ? <EmptyState title={t("evaluation.voice.empty")} hint={t("evaluation.voice.hint")} />
        : <Results data={data} />}
    </>
  );
}
