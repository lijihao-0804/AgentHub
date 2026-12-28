"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useDeferredValue, useEffect, useRef, useState, type FormEvent } from "react";

import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import {
  CatalogEmptyNotice,
  CatalogPageHeader,
  CatalogStatStrip,
  CatalogToolbar,
} from "@/components/catalog/catalog-layout";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { errorHintKey, type AuthInput } from "@/lib/api/client";
import { createAgent, listAgents, type Agent, type KnowledgeBindingMode } from "@/lib/api/agents";
import { listAgentTemplates, type AgentTemplate } from "@/lib/api/agent-templates";
import { listModelProfiles, type ModelProfile } from "@/lib/api/models";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

const EMPTY_FORM = {
  templateKey: "",
  entityLinks: false,
  anchorLinks: false,
  entityCandidates: "",
  entityBytes: "",
  name: "",
  description: "",
  system_prompt: "",
  model_profile_id: "",
  knowledge_binding_mode: "LATEST" as KnowledgeBindingMode,
  memoryScope: "USER" as "USER" | "OFF",
  max_attempts: "",
  max_steps: "",
  max_tool_calls: "",
};

function withTemplate(current: typeof EMPTY_FORM, template: AgentTemplate, templates: AgentTemplate[]) {
  const previous = templates.find((entry) => entry.key === current.templateKey);
  return {
    ...current,
    templateKey: template.key,
    entityLinks: false,
    anchorLinks: false,
    entityCandidates: "",
    entityBytes: "",
    name: !current.name || current.name === previous?.name ? template.name : current.name,
    description: !current.description || current.description === previous?.description ? template.description : current.description,
    system_prompt: template.system_prompt,
  };
}

export default function AgentsPage() {
  return <Suspense fallback={<LoadingState />}><AgentCatalog /></Suspense>;
}

function AgentCatalog() {
  const { t, locale, formatCount, formatDateTime } = useI18n();
  const router = useRouter();
  const templateKey = useSearchParams().get("template");
  const appliedLink = useRef("");
  const { connected, sessionId, workspaceId, permissions } = useFrontendSession();
  const canCreate = permissions?.includes("agent_create") === true;

  const loadAgents = useCallback((auth: AuthInput) => listAgents(auth), []);
  const loadProfiles = useCallback((auth: AuthInput) => listModelProfiles(auth), []);

  const agents = useWorkspaceData<Agent[]>(loadAgents, `agents:${workspaceId}`);
  const profiles = useWorkspaceData<ModelProfile[]>(loadProfiles, `profiles:${workspaceId}`);
  const mutation = useWorkspaceMutation(`agents:${workspaceId}`);

  const [form, setForm] = useState(EMPTY_FORM);
  const createTrigger = useRef<HTMLButtonElement>(null);
  const [showForm, setShowForm] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [search, setSearch] = useState("");
  const deferredSearch = useDeferredValue(search);
  const templates = useWorkspaceData<AgentTemplate[]>(
    (auth: AuthInput) => listAgentTemplates(auth),
    `agent-templates:${workspaceId}`,
  );

  useEffect(() => {
    setForm(EMPTY_FORM);
    setShowForm(false);
    setShowAdvanced(false);
    setSearch("");
  }, [sessionId]);

  useEffect(() => {
    const requested = templates.data?.find((template) => template.key === templateKey);
    const link = `${sessionId}:${templateKey ?? ""}`;
    if (!canCreate || !requested || appliedLink.current === link) return;
    appliedLink.current = link;
    setForm(withTemplate(EMPTY_FORM, requested, templates.data ?? []));
    setShowForm(true);
  }, [canCreate, sessionId, templateKey, templates.data]);

  const copy = locale === "zh-CN"
    ? {
        searchLabel: "搜索智能体",
        searchPlaceholder: "名称、说明或模型",
        clearSearch: "清空搜索",
        result: (visible: number, total: number) => visible === total ? `共 ${formatCount(total)} 个智能体` : `匹配 ${formatCount(visible)} 个，共 ${formatCount(total)} 个`,
        noMatch: "没有匹配的智能体",
        noMatchHint: "换个关键词，或清空搜索查看全部。",
        agents: "智能体",
        profiles: "模型配置",
        templates: "起始模板",
        loading: "加载中",
        unavailable: "不可用",
      }
    : {
        searchLabel: "Search agents",
        searchPlaceholder: "Name, description, or model",
        clearSearch: "Clear search",
        result: (visible: number, total: number) => visible === total ? `${formatCount(total)} ${total === 1 ? "agent" : "agents"}` : `${formatCount(visible)} of ${formatCount(total)}`,
        noMatch: "No matching agents",
        noMatchHint: "Try another term or clear the search.",
        agents: "Agents",
        profiles: "Model profiles",
        templates: "Start templates",
        loading: "Loading",
        unavailable: "Unavailable",
      };

  const agentList = agents.data ?? [];
  const profileList = profiles.data ?? [];
  const normalizedSearch = deferredSearch.trim().toLocaleLowerCase(locale);
  const filteredAgents = normalizedSearch
    ? agentList.filter((agent) =>
        [agent.name, agent.description ?? "", profileLabel(agent.model_profile_id)]
          .some((value) => value.toLocaleLowerCase(locale).includes(normalizedSearch)),
      )
    : agentList;

  if (!connected) {
    return (
      <div className="page glass-build" data-build-area="agents">
        <header className="page-header">
          <h1>{t("agents.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.agents" />
      </div>
    );
  }

  function profileLabel(profileId: string): string {
    const profile = profileList.find((item) => item.id === profileId);
    return profile ? profile.model : t("common.unknown");
  }

  const retrieval = templates.data?.find((item) => item.key === form.templateKey)?.retrieval_config;
  const allowEntity = !retrieval?.evidence_projection && !retrieval?.evidence_set_selector;
  const minCandidates = Math.max(5, retrieval?.rerank_top_k ?? 0);
  const candidates = Number(form.entityCandidates);
  const bytes = Number(form.entityBytes);
  const invalidEntity = form.entityLinks && (
    !allowEntity || !Number.isInteger(candidates) || candidates < minCandidates || candidates > 20 ||
    !Number.isInteger(bytes) || bytes < 2 || bytes > 64000
  );

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canCreate || invalidEntity) return;
    const template = templates.data?.find((item) => item.key === form.templateKey);
    const runtimeConfig = {
      ...template?.runtime_config,
      memory: form.memoryScope === "OFF"
        ? { long_term_memory: false }
        : { long_term_memory: true, scope: form.memoryScope },
      ...(form.max_steps ? { max_steps: Number(form.max_steps) } : {}),
      ...(form.max_tool_calls ? { max_tool_calls: Number(form.max_tool_calls) } : {}),
    };
    const result = await mutation.run((auth) =>
      createAgent(auth, {
        name: form.name.trim(),
        description: form.description.trim() || null,
        system_prompt: form.system_prompt,
        model_profile_id: form.model_profile_id,
        knowledge_binding_mode: form.knowledge_binding_mode,
        retrieval_config: form.entityLinks ? {
          ...retrieval,
          evidence_set_selector: form.anchorLinks ? "anchored_links_v1" : "entity_links_v1",
          candidate_top_k: candidates,
          final_top_k: 4,
          context_budget_bytes: bytes,
        } : retrieval,
        ...(form.max_attempts ? { model_retry_policy: { max_attempts: Number(form.max_attempts) } } : {}),
        runtime_config: runtimeConfig,
      }),
    );
    if (result) {
      setForm(EMPTY_FORM);
      setShowForm(false);
      setShowAdvanced(false);
      agents.reload();
      // The next step of the journey (model → bindings → publish) happens on
      // the detail page; dropping the user back on the list loses momentum.
      router.push(`/agents/${encodeURIComponent(result.id)}`);
    }
  }

  return (
    <div className="page glass-build" data-build-area="agents">
      <CatalogPageHeader
        title={t("agents.title")}
        actions={
          <button
            type="button"
            className="button button-primary"
            ref={createTrigger}
            aria-expanded={showForm}
            aria-controls="catalog-create"
            onClick={() => {
              setShowForm((value) => !value);
              setForm(EMPTY_FORM);
            }}
            disabled={!canCreate || profileList.length === 0}
            title={!canCreate ? t("agents.noPermissionHint") : undefined}
          >
            {t("agents.createAgent")}
          </button>
        }
      />

      <CatalogStatStrip
        items={[
          { label: copy.agents, value: agents.loaded ? formatCount(agentList.length) : agents.loading ? copy.loading : copy.unavailable },
          { label: copy.profiles, value: profiles.loaded ? formatCount(profileList.length) : profiles.loading ? copy.loading : copy.unavailable },
          { label: copy.templates, value: templates.loaded ? formatCount((templates.data ?? []).length) : templates.loading ? copy.loading : copy.unavailable },
        ]}
      />

      {profiles.error && (
        <ErrorState
          code={profiles.error.code}
          message={profiles.error.message || t("errors.loadProfiles")}
          hint={errorHintKey(profiles.error) ? t(errorHintKey(profiles.error)!) : undefined}
          onRetry={profiles.reload}
        />
      )}
      {(showForm || templateKey) && templates.error && (
        <ErrorState code={templates.error.code} message={templates.error.message} onRetry={templates.reload} />
      )}
      {profiles.loaded && profileList.length === 0 && (
        <p className="state-hint">
          {t("agents.needsProfilePrefix")}{" "}
          <Link href="/settings/models">{t("agents.needsProfileLink")}</Link>
          {t("agents.needsProfileSuffix")}
        </p>
      )}

      <div className="build-create-grid">
        <section id="catalog-create" className="build-create-rail" aria-label={t("agents.createAgent")} hidden={!showForm}>
          {showForm && (templates.data?.length ?? 0) > 0 && (
            <div className="template-strip" role="group" aria-label={t("agents.templates.title")}>
              <p className="state-hint">{t("agents.templates.pick")}</p>
              {templates.data!.map((template) => (
                <button
                  type="button"
                  key={template.key}
                  className="overview-card"
                  aria-pressed={form.templateKey === template.key}
                  onClick={() =>
                    setForm((current) => withTemplate(current, template, templates.data ?? []))
                  }
                >
                  <span className="overview-card-title">{template.name}</span>
                  <span className="overview-card-description">{template.description}</span>
                  {template.tool_hints.length > 0 && (
                    <span className="overview-card-cta">{t("agents.templates.toolHints", { hints: template.tool_hints.join(", ") })}</span>
                  )}
                </button>
              ))}
            </div>
          )}
          {showForm && (
            <form className="eval-form" onSubmit={submit} noValidate>
              <p className="eval-form-title">{t("agents.createAgent")}</p>
              <div className="form-grid">
                <label>
                  {t("agents.name")}
                  <input
                    value={form.name}
                    onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))}
                    maxLength={200}
                  />
                </label>
                <label>
                  {t("agents.modelProfile")}
                  <Select
                    value={form.model_profile_id}
                    onChange={(next) => setForm((current) => ({ ...current, model_profile_id: next }))}
                    placeholder={t("agents.selectProfile")}
                    options={profileList.map((profile) => ({ value: profile.id, label: profile.model }))}
                  />
                </label>
                <label>
                  {t("agents.description")}
                  <input
                    value={form.description}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, description: event.target.value }))
                    }
                    maxLength={500}
                  />
                </label>
                <label>
                  {t("agents.bindingMode")}
                  <Select
                    value={form.knowledge_binding_mode}
                    onChange={(next) =>
                      setForm((current) => ({
                        ...current,
                        knowledge_binding_mode: next as KnowledgeBindingMode,
                      }))
                    }
                    options={[
                      { value: "LATEST", label: t("agents.bindingModeLatest") },
                      { value: "PINNED", label: t("agents.bindingModePinned") },
                    ]}
                  />
                  <span className="state-hint">{t("agents.bindingModeHint")}</span>
                </label>
                <label>
                  {t("agents.memoryScope")}
                  <Select
                    value={form.memoryScope}
                    onChange={(next) => setForm((current) => ({
                      ...current, memoryScope: next === "OFF" ? "OFF" : "USER",
                    }))}
                    options={[
                      { value: "USER", label: t("agents.memoryPrivate") },
                      { value: "OFF", label: t("agents.memoryOff") },
                    ]}
                  />
                </label>
              </div>
              <label>
                {t("agents.systemPrompt")}
                <textarea
                  rows={6}
                  value={form.system_prompt}
                  onChange={(event) =>
                    setForm((current) => ({ ...current, system_prompt: event.target.value }))
                  }
                  placeholder={t("agents.systemPromptPlaceholder")}
                />
                <span className="state-hint">{t("agents.systemPromptHint")}</span>
              </label>

              <details open={showAdvanced} onToggle={(event) => setShowAdvanced(event.currentTarget.open)}>
                <summary>{t("agents.advanced")}</summary>
                <p className="state-hint">{t("agents.advancedHint")}</p>
                {allowEntity && minCandidates <= 20 && (
                  <label>
                    <input type="checkbox" checked={form.entityLinks}
                      onChange={(event) => setForm({ ...form, entityLinks: event.target.checked, anchorLinks: false })} />
                    {locale === "zh-CN" ? "本地实体关联检索（最多返回 4 段）" : "Local entity links (up to 4 passages)"}
                  </label>
                )}
                {form.entityLinks && (
                  <div className="form-grid">
                    <label>
                      <input type="checkbox" checked={form.anchorLinks}
                        onChange={(event) => setForm({ ...form, anchorLinks: event.target.checked })} />
                      {locale === "zh-CN" ? "保护直接命中的标题，仅在可达段数增加时替换"
                        : "Protect direct title matches and require more reachable passages"}
                    </label>
                    <label>
                      {locale === "zh-CN" ? "候选段数" : "Candidates"} ({minCandidates}–20)
                      <input type="number" required min={minCandidates} max={20} value={form.entityCandidates}
                        onChange={(event) => setForm({ ...form, entityCandidates: event.target.value })} />
                    </label>
                    <label>
                      {locale === "zh-CN" ? "证据预算（字节）" : "Evidence budget (bytes)"} (2–64000)
                      <input type="number" required min={2} max={64000} value={form.entityBytes}
                        onChange={(event) => setForm({ ...form, entityBytes: event.target.value })} />
                    </label>
                  </div>
                )}
                <div className="form-grid">
                  <label>
                    {t("agents.maxAttempts")}
                    <input
                      type="number"
                      min="1"
                      value={form.max_attempts}
                      onChange={(event) =>
                        setForm((current) => ({ ...current, max_attempts: event.target.value }))
                      }
                    />
                  </label>
                  <label>
                    {t("agents.maxSteps")}
                    <input
                      type="number"
                      min="1"
                      value={form.max_steps}
                      onChange={(event) => setForm((current) => ({ ...current, max_steps: event.target.value }))}
                    />
                  </label>
                  <label>
                    {t("agents.maxToolCalls")}
                    <input
                      type="number"
                      min="1"
                      value={form.max_tool_calls}
                      onChange={(event) =>
                        setForm((current) => ({ ...current, max_tool_calls: event.target.value }))
                      }
                    />
                  </label>
                </div>
              </details>

              <InlineError error={mutation.error} fallback={t("errors.requestFailed")} />
              <div className="form-actions">
                <button
                  type="submit"
                  className="button button-primary"
                  disabled={
                    !canCreate || mutation.pending || invalidEntity ||
                    !form.name.trim() ||
                    !form.model_profile_id ||
                    !form.system_prompt.trim()
                  }
                >
                  {t("agents.createAgent")}
                </button>
                <button type="button" className="button button-ghost" onClick={() => {
                    setShowForm(false);
                    createTrigger.current?.focus();
                  }}>
                  {t("session.cancel")}
                </button>
              </div>
            </form>
          )}
        </section>
        <Panel ariaLabel={t("agents.title")}>
          {agents.error && (
            <ErrorState
              code={agents.error.code}
              message={agents.error.message || t("errors.loadAgents")}
              hint={errorHintKey(agents.error) ? t(errorHintKey(agents.error)!) : undefined}
              onRetry={agents.reload}
            />
          )}
          {agents.loading && !agents.error && <LoadingState />}
          {agents.loaded && !agents.error && agentList.length > 0 && (
            <CatalogToolbar
              searchLabel={copy.searchLabel}
              searchPlaceholder={copy.searchPlaceholder}
              searchValue={search}
              onSearchChange={setSearch}
              resultLabel={copy.result(filteredAgents.length, agentList.length)}
              clearLabel={copy.clearSearch}
            >
              <button type="button" className="button button-ghost" onClick={agents.reload} disabled={agents.loading}>
                {t("common.refresh")}
              </button>
            </CatalogToolbar>
          )}
          {agents.loaded && !agents.error && agentList.length === 0 && (
            <EmptyState
              title={t("agents.noAgents")}
              hint={t("agents.noAgentsHint")}
              actions={
                <button
                  type="button"
                  className="button button-primary"
                  onClick={() => setShowForm(true)}
                  disabled={!canCreate || profileList.length === 0}
                  title={!canCreate ? t("agents.noPermissionHint") : undefined}
                >
                  {t("agents.createAgent")}
                </button>
              }
            />
          )}

          {agents.loaded && !agents.error && agentList.length > 0 && filteredAgents.length === 0 && (
            <CatalogEmptyNotice title={copy.noMatch} hint={copy.noMatchHint} />
          )}

          {filteredAgents.length > 0 && (
            <div className="data-table">
              <table>
                <thead>
                  <tr>
                    <th scope="col">{t("agents.name")}</th>
                    <th scope="col">{t("agents.modelProfile")}</th>
                    <th scope="col">{t("agents.bindingMode")}</th>
                    <th scope="col">{t("agents.promptVersion")}</th>
                    <th scope="col">{t("common.updated")}</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredAgents.map((agent) => (
                    <tr key={agent.id}>
                      <td data-label={t("agents.name")}>
                        <Link href={`/agents/${agent.id}`}>{agent.name}</Link>
                        {agent.description && (
                          <span className="state-hint cell-clamp" title={agent.description}>
                            {agent.description}
                          </span>
                        )}
                      </td>
                      <td className="tight-cell" data-label={t("agents.modelProfile")}>{profileLabel(agent.model_profile_id)}</td>
                      <td className="tight-cell" data-label={t("agents.bindingMode")}>
                        {agent.knowledge_binding_mode === "PINNED"
                          ? t("agents.bindingModeShortPinned")
                          : t("agents.bindingModeShortLatest")}
                      </td>
                      <td className="tight-cell" data-label={t("agents.promptVersion")}>v{agent.prompt_version}</td>
                      <td data-label={t("common.updated")}>
                        {agent.updated_at ? formatDateTime(agent.updated_at) : t("common.none")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
      </div>
    </div>
  );
}
