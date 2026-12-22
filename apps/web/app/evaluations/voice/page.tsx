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
import Benchmarks from "./benchmarks";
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
  const { t, locale, formatDateTime, formatNumber } = useI18n();
  const zh = locale === "zh-CN";
  const [blind, setBlind] = useState(false);
  const [filters, setFilters] = useState(initialFilters);
  const [revision, setRevision] = useState(0);
  const [versions, setVersions] = useState<string[]>([]);
  const [profiles, setProfiles] = useState<string[]>([]);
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
        setVersions(data.versions);
        setProfiles(data.profiles ?? []);
        setResult({ data });
      } catch (error) {
        if (!signal.aborted) {
          setVersions([]);
          setProfiles([]);
          setResult({ error: toApiError(error, "").code || "REQUEST_FAILED" });
        }
      }
    }
    void load();
    return () => controller.abort();
  }, [workspace, token, filters, revision]);

  const { data, error } = result;
  const reports = data?.benchmarks ?? [];
  function change(next: Partial<typeof filters>) {
    setResult({});
    setFilters({ ...filters, ...next });
  }

  function choices(selected: string, values: string[], all: string) {
    return [{ value: "", label: all }, ...Array.from(new Set([...values, selected]))
      .filter(Boolean).map(value => ({ value, label: value }))];
  }

  function select(key: keyof typeof filters, label: string, options: { value: string; label: string }[]) {
    return (
      <div>
        <span>{label}</span>
        <Select value={filters[key]} ariaLabel={label} options={options} onChange={value => {
          if (value === filters[key]) return;
          change({ [key]: value });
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
      <div className={css.switcher}>
        <div role="group" aria-label={zh ? "证据来源" : "Evidence source"}>
          <button type="button" aria-pressed={!blind} onClick={() => setBlind(false)}>
            {zh ? "在线轮次" : "Online turns"} {data && <span>{formatNumber(data.total)}</span>}
          </button>
          <button type="button" aria-pressed={blind} onClick={() => setBlind(true)}>
            {zh ? "独立盲听" : "Blind listening"} {data && <span>{formatNumber(reports.length)}</span>}
          </button>
        </div>
        {data && <time dateTime={data.generated_at}>{t("evaluation.voice.updated")} {formatDateTime(data.generated_at)}</time>}
      </div>
      <div className={css.filters} data-blind={blind}>
        {select("agent_version_id", t("evaluation.voice.version"),
          choices(filters.agent_version_id, versions, t("evaluation.voice.versions")))}
        {select("profile_hash", zh ? "语音配置" : "Voice profile",
          choices(filters.profile_hash, profiles, t("evaluation.voice.profiles")))}
        {!blind && <>
          {select("hours", t("evaluation.voice.hours"), windows.map(value => ({
            value, label: t(`evaluation.voice.h${value}`),
          })))}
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
        </>}
        <button type="button" className="button button-ghost" onClick={() =>
          change(blind ? { agent_version_id: "", profile_hash: "" } : initialFilters)
        }>{t("evaluation.voice.reset")}</button>
      </div>
      {!blind && data?.limited && <strong className={css.warning} role="status">{t("evaluation.voice.limited")}</strong>}
      {error ? <ErrorState code={error} message={t("errors.loadEvaluation")} onRetry={refresh} />
        : !data ? <LoadingState />
        : blind ? <Benchmarks reports={reports} filtered={!!(filters.agent_version_id || filters.profile_hash)} />
        : data.total === 0 ? <EmptyState title={t("evaluation.voice.empty")} hint={t("evaluation.voice.hint")}
          actions={reports.length > 0 && <button type="button" className="button button-ghost" onClick={() => setBlind(true)}>
            {zh ? "查看独立盲听报告" : "View blind listening reports"}
          </button>} />
        : <Results data={data} onFilter={(agent_version_id, profile_hash) => change({ agent_version_id, profile_hash })} />}
    </>
  );
}
