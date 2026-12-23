"use client";

import Link from "next/link";
import { useState } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { ErrorState, LoadingState, SessionRequired } from "@/components/ui/states";
import { useWorkspaceData, type WorkspaceQuery } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { listAgents, listAgentVersions } from "@/lib/api/agents";
import { listExperimentRuns, listExperiments } from "@/lib/api/evaluation";
import { getGatewayComparison } from "@/lib/api/gateway-comparison";
import ComparisonTable from "./table";
import css from "./comparison.module.css";

const PAGE_SIZE = 50;
type Pick = { id: string; name: string };

export default function GatewayComparisonPage() {
  const { connected, sessionId, workspaceId } = useFrontendSession();
  const { t } = useI18n();
  return (
    <div className={`page operations-page operations-evaluations ${css.page}`}>
      <CatalogPageHeader title={t("evaluation.gatewayComparison")} actions={
        <Link className="button button-ghost" href="/evaluations">{t("evaluation.overview.title")}</Link>
      } />
      {connected
        ? <Comparison key={JSON.stringify([sessionId, workspaceId])} workspace={workspaceId} />
        : <SessionRequired contextKey="session.context.evaluations" />}
    </div>
  );
}

// Never display provider messages, request details or arbitrary server error codes.
function Failure({ query }: { query: WorkspaceQuery<unknown> }) {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const status = query.error?.status;
  const message = status === 403
    ? (zh ? "当前账号没有查看权限。" : "Your account does not have access.")
    : status === 404 || status === 422
      ? (zh ? "所选运行或版本不可用，请重新选择。" : "Select an available run or version.")
      : (zh ? "暂时无法加载，请稍后重试。" : "Unable to load. Try again later.");
  return <ErrorState code="" message={message} onRetry={query.reload} />;
}

function Comparison({ workspace }: { workspace: string }) {
  const { locale, formatDateTime, statusLabel } = useI18n();
  const zh = locale === "zh-CN";
  const [offset, setOffset] = useState(0);
  const [experiment, setExperiment] = useState("");
  const [selected, setSelected] = useState<Pick[]>([]);
  const [agent, setAgent] = useState("");
  const [version, setVersion] = useState("");
  const [query, setQuery] = useState<{ ids: string[]; version: string; revision: number } | null>(null);

  const experiments = useWorkspaceData(
    auth => listExperiments(auth, { offset, limit: PAGE_SIZE }), `experiments:${offset}`,
  );
  const runs = useWorkspaceData(auth => listExperimentRuns(auth, experiment), experiment);
  const agents = useWorkspaceData(async auth => (await listAgents(auth, { publishedOnly: true }))
    .filter(a => a.workspace_id === workspace).map(a => ({ value: a.id, label: a.name })), "agents");
  const versions = useWorkspaceData(async auth => (await listAgentVersions(auth, agent))
    .filter(v => v.workspace_id === workspace && v.agent_id === agent)
    .map(v => ({ id: v.id, agent_id: v.agent_id, version_number: v.version_number })), agent);
  const expList = experiments.data?.items.filter(e => e.workspace_id === workspace) ?? [];
  const current = expList.find(e => e.id === experiment);
  const available = runs.data?.filter(r => r.workspace_id === workspace && r.experiment_id === experiment) ?? [];
  const published = versions.data?.filter(v => v.agent_id === agent) ?? [];
  const picked = (id: string) => selected.some(item => item.id === id);
  const runLabel = zh ? "添加运行" : "Add run";
  const expLabel = zh ? "评测实验" : "Experiment";
  const agentLabel = zh ? "生产智能体（可选）" : "Production agent (optional)";
  const versionLabel = zh ? "生产版本" : "Production version";
  const clear = () => { setSelected([]); setAgent(""); setVersion(""); setQuery(null); };
  const page = (next: number) => { setOffset(next); setExperiment(""); };

  return (
    <>
      <section className={css.filters} aria-label={zh ? "选择对照范围" : "Comparison scope"}>
        <div className={css.fields}>
          <div><span>{expLabel}</span>
            <Select value={experiment} ariaLabel={expLabel} onChange={setExperiment}
              disabled={!expList.length || experiments.loading}
              placeholder={experiments.loaded && !expList.length ? (zh ? "暂无实验" : "No experiments") : (zh ? "选择实验" : "Select experiment")}
              options={expList.map(e => ({ value: e.id, label: e.name }))} />
            {(offset > 0 || (experiments.data?.total ?? 0) > PAGE_SIZE) && (
              <div className={css.pages}>
                <button disabled={!offset} onClick={() => page(offset - PAGE_SIZE)}>{zh ? "上一页" : "Previous"}</button>
                <button disabled={offset + PAGE_SIZE >= (experiments.data?.total ?? 0)}
                  onClick={() => page(offset + PAGE_SIZE)}>{zh ? "下一页" : "Next"}</button>
              </div>
            )}
          </div>
          <div><span>{runLabel} · {selected.length}/4</span>
            <Select value="" ariaLabel={runLabel} disabled={!available.length || selected.length >= 4}
              placeholder={selected.length >= 4 ? (zh ? "已选满" : "Limit reached")
                : runs.loaded && !available.length && experiment ? (zh ? "暂无运行" : "No runs") : (zh ? "选择运行" : "Select run")}
              options={available.map(r => ({
                value: r.id, disabled: picked(r.id),
                label: `${r.id.slice(0, 8)} · ${statusLabel(r.status)} · ${formatDateTime(r.created_at)}`,
              }))}
              onChange={id => {
                if (!current || !available.some(r => r.id === id) || picked(id) || selected.length >= 4) return;
                setSelected([...selected, { id, name: current.name }]);
                setQuery(null);
              }} />
          </div>
          <div><span>{agentLabel}</span>
            <Select value={agent} ariaLabel={agentLabel} disabled={!agents.loaded}
              options={[{ value: "", label: zh ? "不对照生产版本" : "No production reference" },
                ...(agents.data ?? [])]}
              onChange={id => { setAgent(id); setVersion(""); setQuery(null); }} />
          </div>
          <div><span>{versionLabel}</span>
            <Select value={version} ariaLabel={versionLabel} disabled={!published.length}
              placeholder={agent && versions.loaded && !published.length ? (zh ? "暂无版本" : "No versions") : (zh ? "选择版本" : "Select version")}
              options={published.map(v => ({ value: v.id, label: `v${v.version_number} · ${v.id.slice(0, 8)}` }))}
              onChange={id => { setVersion(id); setQuery(null); }} />
          </div>
        </div>
        {[experiments, runs, agents, versions].map((source, i) => source.error && <Failure key={i} query={source} />)}
        <div className={css.actions}>
          {!selected.length && <span>{zh ? "可跨实验选择 1–4 次运行。" : "Choose 1–4 runs across experiments."}</span>}
          {selected.map(item => (
            <button key={item.id} className={css.chip} title={item.id}
              aria-label={`${zh ? "移除" : "Remove"} ${item.name} ${item.id.slice(0, 8)}`}
              onClick={() => { setSelected(selected.filter(r => r.id !== item.id)); setQuery(null); }}>
              <span>{item.name}</span> {item.id.slice(0, 8)} ×
            </button>
          ))}
          <div className={css.buttons}>
            {(selected.length > 0 || agent) && <button className="button button-ghost" onClick={clear}>{zh ? "清空" : "Clear"}</button>}
            <button className={`button ${css.compare}`} disabled={!selected.length || Boolean(agent && !version)}
              onClick={() => setQuery({ ids: selected.map(r => r.id), version, revision: (query?.revision ?? 0) + 1 })}>
              {zh ? "查看对照" : "Compare"}
            </button>
          </div>
        </div>
      </section>
      {query && <Report key={JSON.stringify(query)} {...query} />}
    </>
  );
}

function Report({ ids, version }: { ids: string[]; version: string }) {
  const { locale } = useI18n();
  const result = useWorkspaceData(auth => getGatewayComparison(auth, ids, version), JSON.stringify([ids, version]));
  if (result.error) return <Failure query={result} />;
  if (!result.data) return <LoadingState />;
  if (!result.data.rows.length) return <p role="status">{locale === "zh-CN" ? "所选运行暂无对照结果。" : "No results for these runs."}</p>;
  return <ComparisonTable data={result.data} />;
}
