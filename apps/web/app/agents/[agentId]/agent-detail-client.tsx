"use client";
import WorkspaceAccessNotice from "@/components/apps/workspace-access-notice";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import ContextPolicyEditor from "@/components/agents/context-policy-editor";
import AgentReleasePanel from "@/components/agents/agent-release-panel";
import WikiBindingEditor from "@/components/agents/wiki-binding-editor";
import { handleTabListKeyDown } from "@/components/ui/tab-keyboard";
import Breadcrumbs from "@/components/layout/breadcrumbs";
import SnapshotPreview from "@/components/knowledge/snapshot-preview";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import StatusBadge from "@/components/ui/status-badge";
import TechnicalDetails from "@/components/ui/technical-details";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useWorkspaceData, useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { errorHintKey, type AuthInput } from "@/lib/api/client";
import {
  getAgent,
  getAgentKnowledgeBindings,
  getAgentToolBindings,
  createAgentMemory,
  invalidateAgentMemory,
  listAgentMemories,
  listAgentVersions,
  patchAgent,
  preflightAgent,
  publishAgent,
  putAgentKnowledgeBindings,
  putAgentToolBindings,
  reactivateAgentMemory,
  type Agent,
  type AgentMemoryKind,
  type AgentMemoryPage,
  type AgentMemoryScope,
  type AgentMemoryStatus,
  type AgentPreflightResult,
  type AgentKnowledgeBinding,
  type AgentToolBinding,
  type AgentVersion,
  type FrozenContextPolicyProjection,
  type KnowledgeBindingMode,
  type RuntimeConfig,
} from "@/lib/api/agents";
import {
  contextPolicyDraftFromPolicy,
  defaultContextPolicyDraft,
  defaultMemoryDraft,
  extractFrozenContextPolicy,
  hasContextPolicyDependents,
  invalidRuntimeLimitFields,
  memoryDraftFromConfig,
  mergeRuntimeConfigDraft,
  validateContextPolicyDraft,
  validateMemoryDraft,
  type ContextPolicyDraft,
  type MemoryDraft,
  type RuntimeLimitDraft,
} from "@/lib/agents/context-policy";
import { listKnowledgeBases, listSnapshots, type KnowledgeBase, type KnowledgeSnapshot } from "@/lib/api/knowledge";
import { listModelProfiles, type ModelProfile } from "@/lib/api/models";
import { listToolRevisions, listTools, type Tool, type ToolRevision } from "@/lib/api/tools";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";

type Tab = "general" | "model" | "knowledge" | "tools" | "runtime" | "memories" | "versions";

const TABS: Tab[] = ["general", "model", "knowledge", "tools", "runtime", "memories", "versions"];

const TAB_LABEL: Record<Tab, "agents.tab.general" | "agents.tab.model" | "agents.tab.knowledge" | "agents.tab.tools" | "agents.tab.runtime" | "agents.tab.memories" | "agents.tab.versions"> = {
  general: "agents.tab.general",
  model: "agents.tab.model",
  knowledge: "agents.tab.knowledge",
  tools: "agents.tab.tools",
  runtime: "agents.tab.runtime",
  memories: "agents.tab.memories",
  versions: "agents.tab.versions",
};

const MEMORY_PAGE_SIZE = 50;
const MEMORY_SEARCH_DEBOUNCE_MS = 300;
// Matches MAX_SEARCH_LENGTH on the server, which rejects anything longer.
const MEMORY_SEARCH_MAX_LENGTH = 200;

/** Tones for the three memory states, which are not run states. */
const MEMORY_STATUS_TONE: Record<AgentMemoryStatus, "success" | "neutral" | "warning"> = {
  ACTIVE: "success",
  SUPERSEDED: "neutral",
  INVALIDATED: "warning",
};

const MEMORY_KIND_LABEL: Record<
  AgentMemoryKind,
  "agents.memory.kind.FACT" | "agents.memory.kind.PREFERENCE" | "agents.memory.kind.DECISION" | "agents.memory.kind.CONSTRAINT"
> = {
  FACT: "agents.memory.kind.FACT",
  PREFERENCE: "agents.memory.kind.PREFERENCE",
  DECISION: "agents.memory.kind.DECISION",
  CONSTRAINT: "agents.memory.kind.CONSTRAINT",
};

const MEMORY_STATUS_LABEL: Record<
  AgentMemoryStatus,
  "agents.memory.status.ACTIVE" | "agents.memory.status.SUPERSEDED" | "agents.memory.status.INVALIDATED"
> = {
  ACTIVE: "agents.memory.status.ACTIVE",
  SUPERSEDED: "agents.memory.status.SUPERSEDED",
  INVALIDATED: "agents.memory.status.INVALIDATED",
};

/** Shown wherever the resolved spec does not carry a field. */
const MISSING = "—";

const MEMORY_SELECTION_COPY = {
  "zh-CN": {
    label: "长时记忆召回策略",
    legacy: "默认原策略",
    lexical: "词面过滤实验策略",
    hint: "词面过滤只按词面重叠召回，可能漏掉同义词或跨语言表达；这只是一个实验候选，不代表语义质量已验证。",
    requiresLongTerm: "选择召回策略时，必须同时启用长时记忆。",
  },
  "en-US": {
    label: "Long-term memory retrieval strategy",
    legacy: "Default legacy strategy",
    lexical: "Lexical-overlap experiment",
    hint: "Lexical filtering uses word overlap only. It can miss synonyms and cross-language wording; this is an experiment candidate, not evidence that semantic quality has been validated.",
    requiresLongTerm:
      "Selecting a retrieval strategy requires long-term memory to be enabled.",
  },
} as const;

/**
 * The publish preview is read out of the server's resolved spec and
 * nothing else — never out of the current drafts, selects or binding
 * rows, which may already have moved on. Shapes are read defensively:
 * an unexpected shape renders as missing rather than as a guess.
 */
function specObject(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function specText(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

function specCount(value: unknown): number | null {
  return Array.isArray(value) ? value.length : null;
}

export default function AgentDetailClient({ agentId }: { agentId: string }) {
  const { t, formatDateTime, locale } = useI18n();
  const { connected, sessionId, workspaceId, permissions } = useFrontendSession();
  // Unknown or revoked access stays read-only while membership is refreshed.
  const cannotPublish = permissions?.includes("agent_edit") !== true;

  const scope = `${workspaceId}:${agentId}`;
  const mutationScope = `${scope}:${cannotPublish ? "read-only" : "edit"}`;
  const [tab, setTab] = useState<Tab>("general");
  const [notice, setNotice] = useState<string | null>(null);
  /**
   * Memory browsing state. It lives outside the drafts because nothing here
   * is edited and submitted — the list is a view, and the two buttons act on
   * the server immediately.
   */
  const reviewSession = `${sessionId}:${scope}`;
  const [draftSession, setDraftSession] = useState(reviewSession);
  const [reviewScope, setReviewScope] = useState<AgentMemoryScope>("private");
  const [memoryStatus, setMemoryStatus] = useState<AgentMemoryStatus | "">("");
  const [memoryKind, setMemoryKind] = useState<AgentMemoryKind | "">("");
  const [memoryOffset, setMemoryOffset] = useState(0);
  /**
   * Two variables for one box: what the user is typing, and what has been
   * asked of the server. Every keystroke would otherwise be a request, and
   * the answers would race each other back.
   */
  const [memoryQueryInput, setMemoryQueryInput] = useState("");
  const [newMemoryContent, setNewMemoryContent] = useState("");
  const [newMemoryKind, setNewMemoryKind] = useState<AgentMemoryKind>("PREFERENCE");
  const [memoryQuery, setMemoryQuery] = useState("");
  /**
   * A READY preflight, valid only for this session generation, this
   * workspace, this agent and the draft as it stood when the check ran.
   * It gates the confirmation panel; it is never a publish permit.
   */
  const [preflight, setPreflight] = useState<AgentPreflightResult | null>(null);
  const previewGeneration = useRef(0);
  /** True once a draft write has dropped a preview the user had open. */
  const [preflightStale, setPreflightStale] = useState(false);
  const [publishResult, setPublishResult] = useState<{
    version: number;
    hash: string;
    versionId: string;
  } | null>(null);

  const loadAgent = useCallback((auth: AuthInput) => getAgent(auth, agentId), [agentId]);
  const loadVersions = useCallback((auth: AuthInput) => listAgentVersions(auth, agentId), [agentId]);
  const loadProfiles = useCallback((auth: AuthInput) => listModelProfiles(auth), []);
  const loadBases = useCallback((auth: AuthInput) => listKnowledgeBases(auth), []);
  const loadTools = useCallback((auth: AuthInput) => listTools(auth), []);
  const loadKnowledgeBindings = useCallback(
    (auth: AuthInput) => getAgentKnowledgeBindings(auth, agentId),
    [agentId],
  );
  const loadToolBindings = useCallback((auth: AuthInput) => getAgentToolBindings(auth, agentId), [agentId]);
  const canReview = permissions?.some(p => p === "agent_run" || p === "agent_edit") === true;
  // A session transition renders before the draft reset effect runs. Never
  // display or send the previous user's filters with the new authorization.
  const reviewing = connected && canReview && draftSession === reviewSession && tab === "memories";
  const reviewKey = `agent-memories:${scope}:${sessionId}:${reviewScope}:${memoryStatus}:${memoryKind}:${memoryQuery}:${memoryOffset}`;
  const memoryRequest = useRef<AbortController | null>(null);
  useEffect(() => () => memoryRequest.current?.abort(), [reviewKey, reviewing]);
  const loadMemories = useCallback(
    async (auth: AuthInput) => {
      // A → B → A must not join the first A's in-flight GET.
      memoryRequest.current?.abort();
      const controller = new AbortController();
      memoryRequest.current = controller;
      const page = await listAgentMemories(auth, agentId, {
        signal: controller.signal,
        scope: reviewScope,
        status: memoryStatus || undefined,
        kind: memoryKind || undefined,
        q: memoryQuery || undefined,
        limit: MEMORY_PAGE_SIZE,
        offset: memoryOffset,
      });
      return { ...page, reviewKey };
    },
    [agentId, reviewKey, reviewScope, memoryStatus, memoryKind, memoryQuery, memoryOffset],
  );

  // Typing settles before the server hears about it. Also resets to the first
  // page, because page 3 of the old search is not page 3 of the new one.
  useEffect(() => {
    if (memoryQueryInput.trim() === memoryQuery) return;
    const timer = setTimeout(() => {
      setMemoryQuery(memoryQueryInput.trim());
      setMemoryOffset(0);
    }, MEMORY_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [memoryQueryInput, memoryQuery]);

  const agent = useWorkspaceData<Agent>(loadAgent, `agent:${scope}`);
  const versions = useWorkspaceData<AgentVersion[]>(loadVersions, `agent-versions:${scope}`);
  const profiles = useWorkspaceData<ModelProfile[]>(loadProfiles, `profiles:${workspaceId}`);
  const bases = useWorkspaceData<KnowledgeBase[]>(loadBases, `knowledge-bases:${workspaceId}`);
  const tools = useWorkspaceData<Tool[]>(loadTools, `tools:${workspaceId}`);
  const knowledgeBindings = useWorkspaceData<AgentKnowledgeBinding[]>(
    loadKnowledgeBindings,
    `agent-knowledge-bindings:${scope}`,
  );
  const toolBindings = useWorkspaceData<AgentToolBinding[]>(
    loadToolBindings,
    `agent-tool-bindings:${scope}`,
  );

  // The key carries the filter and page so an in-flight load for the
  // previous filter cannot write itself back over the new one.
  const memoryMutation = useWorkspaceMutation(`${reviewKey}:${reviewing}`);
  const writeDenied = memoryMutation.error?.status === 403 || memoryMutation.error?.status === 401;
  const memories = useWorkspaceData<AgentMemoryPage & { reviewKey: string }>(
    loadMemories,
    reviewing && !writeDenied ? reviewKey : "agent-memories:inactive",
    { enabled: reviewing && !writeDenied },
  );
  // The workspace hook clears old data in an effect. Never paint that data
  // under a new scope, session or page, even in the preceding render.
  const page = reviewing && !writeDenied && memories.data?.reviewKey === reviewKey
    ? memories.data : null;
  useEffect(() => {
    if (page && memoryOffset > 0 && page.total <= memoryOffset) {
      setMemoryOffset(Math.floor(Math.max(0, page.total - 1) / MEMORY_PAGE_SIZE) * MEMORY_PAGE_SIZE);
    }
  }, [page, memoryOffset]);

  const agentMutation = useWorkspaceMutation(`agent:${mutationScope}`);
  const knowledgeMutation = useWorkspaceMutation(`agent-knowledge-bindings:${mutationScope}`);
  const toolMutation = useWorkspaceMutation(`agent-tool-bindings:${mutationScope}`);
  const preflightMutation = useWorkspaceMutation(`agent-preflight:${mutationScope}`);
  const publishMutation = useWorkspaceMutation(`agent-publish:${mutationScope}`);
  const draftSaving = agentMutation.pending || knowledgeMutation.pending || toolMutation.pending;

  useEffect(() => {
    previewGeneration.current += 1;
    setPreflight(null);
    setPreflightStale(false);
  }, [mutationScope, sessionId]);

  // ---- Editable drafts, hydrated from the server projection ----
  const [general, setGeneral] = useState({ name: "", description: "", system_prompt: "" });
  const [model, setModel] = useState({ model_profile_id: "", max_attempts: "" });
  const [bindingMode, setBindingMode] = useState<KnowledgeBindingMode>("LATEST");
  const [runtime, setRuntime] = useState<RuntimeLimitDraft>({
    max_steps: "",
    max_tool_calls: "",
    max_identical_calls: "",
    max_parallel_reads: "",
    reserved_output_tokens: "",
    max_retrieval_tokens: "",
    max_tool_result_tokens: "",
  });
  // Booleans, so they live outside `runtime`: that state is all numeric
  // strings and is validated as such.
  const [memory, setMemory] = useState<MemoryDraft>(defaultMemoryDraft);
  const [contextPolicy, setContextPolicy] = useState<ContextPolicyDraft>(
    defaultContextPolicyDraft,
  );
  const [knowledgeDraft, setKnowledgeDraft] = useState<AgentKnowledgeBinding[]>([]);
  const [toolDraft, setToolDraft] = useState<AgentToolBinding[]>([]);

  // A session change or a different agent invalidates every local draft.
  useEffect(() => {
    setTab("general");
    setNotice(null);
    setPublishResult(null);
    setGeneral({ name: "", description: "", system_prompt: "" });
    setModel({ model_profile_id: "", max_attempts: "" });
    setBindingMode("LATEST");
    setRuntime({
      max_steps: "",
      max_tool_calls: "",
      max_identical_calls: "",
      max_parallel_reads: "",
      reserved_output_tokens: "",
      max_retrieval_tokens: "",
      max_tool_result_tokens: "",
    });
    setMemory(defaultMemoryDraft());
    setContextPolicy(defaultContextPolicyDraft());
    setKnowledgeDraft([]);
    setToolDraft([]);
  }, [sessionId, agentId]);

  useEffect(() => {
    setDraftSession(reviewSession);
    setReviewScope("private");
    setNewMemoryContent("");
    setNewMemoryKind("PREFERENCE");
    setMemoryStatus("");
    setMemoryKind("");
    setMemoryQueryInput("");
    setMemoryQuery("");
    setMemoryOffset(0);
  }, [reviewSession, canReview]);

  const loadedAgent = agent.data;
  useEffect(() => {
    if (!loadedAgent) return;
    setGeneral({
      name: loadedAgent.name,
      description: loadedAgent.description ?? "",
      system_prompt: loadedAgent.system_prompt,
    });
    setModel({
      model_profile_id: loadedAgent.model_profile_id,
      max_attempts:
        loadedAgent.model_retry_policy?.max_attempts != null
          ? String(loadedAgent.model_retry_policy.max_attempts)
          : "",
    });
    setBindingMode((loadedAgent.knowledge_binding_mode as KnowledgeBindingMode) ?? "LATEST");
    const runtimeConfig = loadedAgent.runtime_config ?? {};
    const budget = runtimeConfig.context_budget ?? {};
    setRuntime({
      max_steps: runtimeConfig.max_steps != null ? String(runtimeConfig.max_steps) : "",
      max_tool_calls: runtimeConfig.max_tool_calls != null ? String(runtimeConfig.max_tool_calls) : "",
      max_identical_calls:
        runtimeConfig.max_identical_calls != null ? String(runtimeConfig.max_identical_calls) : "",
      max_parallel_reads:
        runtimeConfig.max_parallel_reads != null ? String(runtimeConfig.max_parallel_reads) : "",
      reserved_output_tokens:
        budget.reserved_output_tokens != null ? String(budget.reserved_output_tokens) : "",
      max_retrieval_tokens: budget.max_retrieval_tokens != null ? String(budget.max_retrieval_tokens) : "",
      max_tool_result_tokens:
        budget.max_tool_result_tokens != null ? String(budget.max_tool_result_tokens) : "",
    });
    // Absent means off, which is what every agent published before memory
    // existed meant.
    setMemory(memoryDraftFromConfig(runtimeConfig.memory));
    setContextPolicy(contextPolicyDraftFromPolicy(runtimeConfig.context_policy));
  }, [loadedAgent]);

  const loadedKnowledgeBindings = knowledgeBindings.data;
  useEffect(() => {
    if (loadedKnowledgeBindings) setKnowledgeDraft(loadedKnowledgeBindings);
  }, [loadedKnowledgeBindings]);

  const loadedToolBindings = toolBindings.data;
  useEffect(() => {
    if (loadedToolBindings) setToolDraft(loadedToolBindings);
  }, [loadedToolBindings]);

  if (!connected) {
    return (
      <div className="page glass-build" data-build-area="agents">
        <header className="page-header">
          <h1>{t("agents.detail")}</h1>
        </header>
        <SessionRequired contextKey="session.context.agents" />
      </div>
    );
  }

  const profileList = profiles.data ?? [];
  const baseList = bases.data ?? [];
  const toolList = tools.data ?? [];
  const versionList = versions.data ?? [];
  const memoryList = page?.items ?? [];
  const memoryTotal = page?.total ?? 0;
  // `memoryQueryInput` rather than `memoryQuery` so the button appears as soon
  // as there is something to clear, not a debounce later.
  const memoryFiltered =
    reviewScope !== "private" || memoryStatus !== "" || memoryKind !== "" || memoryQueryInput.trim() !== "";
  const runtimeValuesValid = invalidRuntimeLimitFields(runtime).length === 0;
  const memoryDraftValidation = validateMemoryDraft(memory);
  const memorySelectionCopy =
    locale === "zh-CN"
      ? MEMORY_SELECTION_COPY["zh-CN"]
      : MEMORY_SELECTION_COPY["en-US"];
  const contextPolicyValidation = validateContextPolicyDraft(contextPolicy);
  const currentRuntimeConfig = loadedAgent?.runtime_config ?? {};
  const hasExistingContextPolicy = currentRuntimeConfig.context_policy != null;
  const contextPolicyClearBlocked =
    hasExistingContextPolicy &&
    hasContextPolicyDependents(currentRuntimeConfig) &&
    !contextPolicy.enabled;
  const latestPublishedContext = versionList.reduce<{
    version: AgentVersion;
    policy: FrozenContextPolicyProjection;
  } | null>((latest, version) => {
    const policy = extractFrozenContextPolicy(version.resolved_spec);
    if (!policy) return latest;
    if (!latest || version.version_number > latest.version.version_number) {
      return { version, policy };
    }
    return latest;
  }, null);
  const preflightContextPolicy = preflight
    ? extractFrozenContextPolicy(preflight.resolved_spec)
    : null;

  // Preview figures come from the server's resolved spec, never from the
  // drafts above; a field the spec does not carry is shown as missing.
  const preflightSpec = preflight ? specObject(preflight.resolved_spec) : null;
  const preflightModel = specObject(preflightSpec?.model);
  const preflightProvider = specText(preflightModel?.provider);
  const preflightModelName = specText(preflightModel?.model);
  const preflightKnowledgeCount = specCount(specObject(preflightSpec?.retrieval)?.knowledge_bindings);
  const preflightToolCount = specCount(preflightSpec?.tools);
  // Only an explicit declaration counts; the profile is read as-is.
  const selectedProfileSupportsTools =
    profileList.find((profile) => profile.id === model.model_profile_id)?.capabilities?.tool_calling === true;

  /**
   * Any draft write makes an earlier readiness check describe a draft
   * that no longer exists, so the preview and its confirmation go away.
   * The next publish attempt re-runs the check; nothing re-runs silently.
   */
  function invalidatePreflight() {
    previewGeneration.current += 1;
    setPreflightStale((stale) => stale || preflight !== null || preflightMutation.pending);
    setPreflight(null);
    preflightMutation.clearError();
  }

  async function saveGeneral(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (cannotPublish) return;
    setNotice(null);
    invalidatePreflight();
    const result = await agentMutation.run((auth) =>
      patchAgent(auth, agentId, {
        name: general.name.trim(),
        description: general.description.trim() || null,
        system_prompt: general.system_prompt,
      }),
    );
    if (result) {
      setNotice(t("agents.saved"));
      agent.reload();
    }
  }

  async function saveModel(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (cannotPublish) return;
    setNotice(null);
    invalidatePreflight();
    const result = await agentMutation.run((auth) =>
      patchAgent(auth, agentId, {
        model_profile_id: model.model_profile_id,
        ...(model.max_attempts ? { model_retry_policy: { max_attempts: Number(model.max_attempts) } } : {}),
      }),
    );
    if (result) {
      setNotice(t("agents.saved"));
      agent.reload();
    }
  }

  async function saveRuntime(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (cannotPublish) return;
    setNotice(null);
    if (
      !runtimeValuesValid ||
      !memoryDraftValidation.valid ||
      !contextPolicyValidation.valid ||
      contextPolicyClearBlocked
    ) {
      return;
    }
    invalidatePreflight();
    const runtimeConfig: RuntimeConfig = mergeRuntimeConfigDraft({
      currentRuntime: currentRuntimeConfig,
      runtimeDraft: runtime,
      memoryDraft: memory,
      contextDraft: contextPolicy,
    });

    const result = await agentMutation.run((auth) => patchAgent(auth, agentId, { runtime_config: runtimeConfig }));
    if (result) {
      setContextPolicy(contextPolicyDraftFromPolicy(result.runtime_config.context_policy));
      setMemory(memoryDraftFromConfig(result.runtime_config.memory));
      setNotice(t("agents.saved"));
      agent.reload();
    }
  }

  async function saveKnowledgeBindings() {
    if (cannotPublish) return;
    setNotice(null);
    invalidatePreflight();
    const draft = knowledgeDraft.filter((binding) => binding.knowledge_base_id);
    // The agent-level default mode travels with the agent, the per-base
    // modes travel with the collection; both are replaced wholesale.
    const modeResult = await agentMutation.run((auth) =>
      patchAgent(auth, agentId, { knowledge_binding_mode: bindingMode }),
    );
    if (!modeResult) return;
    const result = await knowledgeMutation.run((auth) => putAgentKnowledgeBindings(auth, agentId, draft));
    if (result) {
      setNotice(t("agents.bindingsSaved"));
      knowledgeBindings.reload();
      agent.reload();
    }
  }

  async function saveToolBindings() {
    if (cannotPublish) return;
    setNotice(null);
    invalidatePreflight();
    const draft = toolDraft.filter((binding) => binding.tool_id);
    const result = await toolMutation.run((auth) => putAgentToolBindings(auth, agentId, draft));
    if (result) {
      setNotice(t("agents.bindingsSaved"));
      toolBindings.reload();
    }
  }

  /**
   * Publishing starts with a server-side readiness check. Nothing is
   * written and no confirmation panel opens until it comes back READY;
   * a failed check reports the backend's error code and stops here.
   */
  async function startPreflight() {
    if (cannotPublish || draftSaving) return;
    const generation = ++previewGeneration.current;
    setNotice(null);
    setPublishResult(null);
    setPreflight(null);
    setPreflightStale(false);
    publishMutation.clearError();
    const result = await preflightMutation.run((auth) => preflightAgent(auth, agentId));
    if (result && generation === previewGeneration.current) setPreflight(result);
  }

  /**
   * Both overrides reload rather than patching the row in place: invalidating
   * can change which page a memory falls on, and reactivating can be refused
   * by the backend when an identical memory has since become active.
   */
  async function overrideMemory(memoryId: string, next: "INVALIDATE" | "REACTIVATE") {
    const entry = memoryList.find((item) => item.id === memoryId);
    if (!entry?.owner_user_id) return;
    setNotice(null);
    const result = await memoryMutation.run((auth) =>
      next === "INVALIDATE"
        ? invalidateAgentMemory(auth, agentId, memoryId)
        : reactivateAgentMemory(auth, agentId, memoryId),
    );
    if (result) memories.reload();
  }

  async function runPublish() {
    if (
      cannotPublish ||
      draftSaving ||
      !preflight ||
      preflight.agent_id !== agentId ||
      preflight.workspace_id !== workspaceId ||
      preflight.status !== "READY"
    ) return;
    setNotice(null);
    setPreflight(null);
    const result = await publishMutation.run((auth) =>
      publishAgent(auth, agentId, preflight.resolved_spec_hash),
    );
    if (result) {
      setPublishResult({
        version: result.version_number,
        hash: result.resolved_spec_hash,
        versionId: result.agent_version_id,
      });
      versions.reload();
    }
  }

  return (
    <div className="page glass-build" data-build-area="agents">
      <Breadcrumbs
        items={[
          { label: t("nav.agents"), href: "/agents" },
          { label: loadedAgent?.name ?? t("agents.detail") },
        ]}
      />
      <header className="page-header">
        <h1>{loadedAgent?.name ?? t("agents.detail")}</h1>
      </header>

      <div className="page-toolbar">
        {/* The Playground only runs published versions, never the draft. */}
        {versionList.length > 0 && (
          <Link className="button button-ghost" href={`/agents/${agentId}/chat`}>
            {t("agents.chat.entry")}
          </Link>
        )}
        {versionList.length > 0 ? (
          <Link className="button button-ghost" href={`/agents/${agentId}/playground`}>
            {t("agents.playground.open")}
          </Link>
        ) : (
          <button type="button" className="button button-ghost" disabled>
            {t("agents.playground.open")}
          </button>
        )}
        <button
          type="button"
          className="button button-primary"
          onClick={() => void startPreflight()}
          disabled={draftSaving || preflightMutation.pending || publishMutation.pending || !loadedAgent || cannotPublish}
          title={permissions !== null && cannotPublish ? t("agents.noPermissionHint") : undefined}
        >
          {preflightMutation.pending ? t("agents.checkingReadiness") : t("agents.publish")}
        </button>
      </div>
      {cannotPublish && <WorkspaceAccessNotice denied="agents.noPermissionHint" />}

      {notice && <p className="inline-notice">{notice}</p>}
      {publishResult && (
        <div>
          <p className="inline-notice">
            {t("agents.publishedVersion", { version: publishResult.version })}{" "}
            {/* The Playground button just became usable: point at it directly,
                preloaded with the version that was just published. */}
            <Link
              className="button button-ghost"
              href={`/agents/${agentId}/playground?version=${encodeURIComponent(publishResult.versionId)}`}
            >
              {t("agents.goVerify")}
            </Link>
          </p>
          <TechnicalDetails value={{ resolved_spec_hash: publishResult.hash }} />
        </div>
      )}
      <InlineError error={publishMutation.error} fallback={t("errors.requestFailed")} />

      {(preflightStale || publishMutation.error?.code === "AGENT_PREFLIGHT_STALE") && !preflight && !preflightMutation.pending && (
        <p className="state-hint">{t("agents.preflightStale")}</p>
      )}
      {preflightMutation.pending && <p className="state-hint">{t("agents.checkingReadiness")}</p>}
      <InlineError error={preflightMutation.error} fallback={t("errors.requestFailed")} />

      {preflight && (
        <Panel
          ariaLabel={t("agents.publishPreview")}
          title={t("agents.publishPreview")}
        >
          <p className="inline-notice">{t("agents.readyToPublish")}</p>
          <dl className="key-values">
            <div className="key-value-row">
              <dt>{t("agents.schemaVersion")}</dt>
              <dd>{preflight.spec_schema_version}</dd>
            </div>
            <div className="key-value-row">
              <dt>{t("agents.draftCheckedAt")}</dt>
              <dd>{formatDateTime(preflight.draft_updated_at)}</dd>
            </div>
            <div className="key-value-row">
              <dt>{t("agents.tab.model")}</dt>
              <dd>
                {preflightProvider || preflightModelName ? (
                  <code>{`${preflightProvider ?? MISSING} / ${preflightModelName ?? MISSING}`}</code>
                ) : (
                  MISSING
                )}
              </dd>
            </div>
            <div className="key-value-row">
              <dt>{t("agents.tab.knowledge")}</dt>
              <dd>
                {preflightKnowledgeCount === null
                  ? MISSING
                  : t("agents.knowledgeBindingCount", { count: preflightKnowledgeCount })}
              </dd>
            </div>
            <div className="key-value-row">
              <dt>{t("agents.tab.tools")}</dt>
              <dd>
                {preflightToolCount === null
                  ? MISSING
                  : t("agents.toolBindingCount", { count: preflightToolCount })}
              </dd>
            </div>
          </dl>
          <TechnicalDetails summary={t("agents.resolvedSpec")} value={{ resolved_spec_hash: preflight.resolved_spec_hash, resolved_spec: preflight.resolved_spec }} />
          <p className="state-hint">{t("agents.preflightNotGuarantee")}</p>
          <p className="state-hint">{t("agents.publishConfirm")}</p>
          <div className="form-actions">
            <button
              type="button"
              className="button button-primary"
              onClick={() => void runPublish()}
              disabled={draftSaving || publishMutation.pending || cannotPublish}
            >
              {t("agents.publishNow")}
            </button>
            <button type="button" className="button button-ghost" onClick={() => setPreflight(null)}>
              {t("session.cancel")}
            </button>
          </div>
        </Panel>
      )}

      {agent.error && (
        <ErrorState
          code={agent.error.code}
          message={agent.error.message || t("errors.loadAgent")}
          hint={errorHintKey(agent.error) ? t(errorHintKey(agent.error)!) : undefined}
          onRetry={agent.reload}
        />
      )}
      {agent.loading && !agent.error && <LoadingState />}

      <div className="tab-strip build-tabs" role="tablist" aria-label={t("agents.sections")} onKeyDown={handleTabListKeyDown}>
        {TABS.map((item) => (
          <button
            key={item}
            type="button"
            role="tab"
            id={`agent-tab-${item}`}
            aria-controls="agent-tab-panel"
            tabIndex={tab === item ? 0 : -1}
            aria-selected={tab === item}
            className={tab === item ? "button button-primary" : "button button-ghost"}
            onClick={() => setTab(item)}
          >
            {t(TAB_LABEL[item])}
          </button>
        ))}
      </div>

      <div id="agent-tab-panel" role="tabpanel" aria-labelledby={`agent-tab-${tab}`} tabIndex={0}>
        <InlineError error={agentMutation.error} fallback={t("errors.requestFailed")} />
      {tab === "general" && loadedAgent && (
        <Panel ariaLabel={t("agents.tab.general")} title={t("agents.tab.general")}>
          <form className="eval-form" onSubmit={saveGeneral} noValidate>
            <div className="form-grid">
              <label>
                {t("agents.name")}
                <input
                  value={general.name}
                  onChange={(event) => setGeneral((current) => ({ ...current, name: event.target.value }))}
                  maxLength={200}
                />
              </label>
              <label>
                {t("agents.description")}
                <input
                  value={general.description}
                  onChange={(event) =>
                    setGeneral((current) => ({ ...current, description: event.target.value }))
                  }
                  maxLength={500}
                />
              </label>
            </div>
            <label>
              {t("agents.systemPrompt")}
              <textarea
                rows={10}
                value={general.system_prompt}
                onChange={(event) =>
                  setGeneral((current) => ({ ...current, system_prompt: event.target.value }))
                }
              />
            </label>
            <dl className="key-values">
              <div className="key-value-row">
                <dt>{t("agents.promptVersion")}</dt>
                <dd>v{loadedAgent.prompt_version}</dd>
              </div>
              <div className="key-value-row">
                <dt>{t("common.updated")}</dt>
                <dd>{formatDateTime(loadedAgent.updated_at)}</dd>
              </div>
            </dl>
            <div className="form-actions">
              <button type="submit" className="button button-primary" disabled={agentMutation.pending || cannotPublish}>
                {t("common.save")}
              </button>
            </div>
          </form>
        </Panel>
      )}

      {tab === "model" && loadedAgent && (
        <Panel ariaLabel={t("agents.tab.model")} title={t("agents.tab.model")}>
          <form className="eval-form" onSubmit={saveModel} noValidate>
            <div className="form-grid">
              <label>
                {t("agents.modelProfile")}
                <Select
                  value={model.model_profile_id}
                  onChange={(next) => setModel((current) => ({ ...current, model_profile_id: next }))}
                  placeholder={t("agents.selectProfile")}
                  options={profileList.map((profile) => ({ value: profile.id, label: profile.model }))}
                />
              </label>
              <label>
                {t("agents.maxAttempts")}
                <input
                  type="number"
                  min="1"
                  value={model.max_attempts}
                  onChange={(event) =>
                    setModel((current) => ({ ...current, max_attempts: event.target.value }))
                  }
                />
              </label>
            </div>
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={agentMutation.pending || cannotPublish || !model.model_profile_id}
              >
                {t("common.save")}
              </button>
            </div>
          </form>
        </Panel>
      )}

      {tab === "knowledge" && (
        <Panel ariaLabel={t("agents.tab.knowledge")} title={t("agents.tab.knowledge")}>
          <p className="state-hint">{t("agents.knowledgeHint")}</p>

          {knowledgeBindings.error && (
            <ErrorState
              code={knowledgeBindings.error.code}
              message={knowledgeBindings.error.message || t("errors.loadBindings")}
              hint={
                errorHintKey(knowledgeBindings.error) ? t(errorHintKey(knowledgeBindings.error)!) : undefined
              }
              onRetry={knowledgeBindings.reload}
            />
          )}
          {knowledgeBindings.loading && !knowledgeBindings.error && <LoadingState />}

          <label>
            {t("agents.defaultBindingMode")}
            <Select
              value={bindingMode}
              onChange={(next) => setBindingMode(next as KnowledgeBindingMode)}
              options={[
                { value: "LATEST", label: t("agents.bindingModeLatest") },
                { value: "PINNED", label: t("agents.bindingModePinned") },
              ]}
            />
          </label>

          <div className="binding-rows">
            {knowledgeDraft.map((binding, index) => (
              <KnowledgeBindingRow
                key={`${binding.knowledge_base_id}-${index}`}
                binding={binding}
                bases={baseList}
                onChange={(next) =>
                  setKnowledgeDraft((current) =>
                    current.map((item, position) => (position === index ? next : item)),
                  )
                }
                onRemove={() =>
                  setKnowledgeDraft((current) => current.filter((_, position) => position !== index))
                }
              />
            ))}
          </div>

          {knowledgeBindings.loaded && knowledgeDraft.length === 0 && (
            <EmptyState title={t("agents.noKnowledgeBindings")} />
          )}

          <InlineError error={knowledgeMutation.error} fallback={t("errors.requestFailed")} />

          <div className="form-actions">
            <button
              type="button"
              className="button button-ghost"
              onClick={() =>
                setKnowledgeDraft((current) => [
                  ...current,
                  { knowledge_base_id: "", binding_mode: "LATEST", snapshot_id: null },
                ])
              }
              disabled={baseList.length === 0}
              title={baseList.length === 0 ? t("agents.noBasesHint") : undefined}
            >
              {t("agents.addBinding")}
            </button>
            {baseList.length === 0 && (
              <Link className="button button-ghost" href="/knowledge">
                {t("agents.goCreateBase")}
              </Link>
            )}
            <button
              type="button"
              className="button button-primary"
              onClick={() => void saveKnowledgeBindings()}
              disabled={knowledgeMutation.pending || agentMutation.pending || cannotPublish}
            >
              {t("agents.saveBindings")}
            </button>
          </div>
          <WikiBindingEditor
            agentId={agentId}
            bases={baseList}
            versions={versionList}
            canEdit={!cannotPublish}
            onChanged={invalidatePreflight}
          />
        </Panel>
      )}

      {tab === "tools" && (
        <Panel ariaLabel={t("agents.tab.tools")} title={t("agents.tab.tools")}>
          <p className="state-hint">{t("agents.toolsHint")}</p>
          {/* Advisory only — the backend stays the authority on publish. */}
          {toolDraft.length > 0 && !selectedProfileSupportsTools && (
            <p className="inline-notice">{t("agents.toolCallingWarning")}</p>
          )}

          {toolBindings.error && (
            <ErrorState
              code={toolBindings.error.code}
              message={toolBindings.error.message || t("errors.loadBindings")}
              hint={errorHintKey(toolBindings.error) ? t(errorHintKey(toolBindings.error)!) : undefined}
              onRetry={toolBindings.reload}
            />
          )}
          {toolBindings.loading && !toolBindings.error && <LoadingState />}

          <div className="binding-rows">
            {toolDraft.map((binding, index) => (
              <ToolBindingRow
                key={`${binding.tool_id}-${index}`}
                binding={binding}
                tools={toolList}
                onChange={(next) =>
                  setToolDraft((current) =>
                    current.map((item, position) => (position === index ? next : item)),
                  )
                }
                onRemove={() =>
                  setToolDraft((current) => current.filter((_, position) => position !== index))
                }
              />
            ))}
          </div>

          {toolBindings.loaded && toolDraft.length === 0 && <EmptyState title={t("agents.noToolBindings")} />}

          <InlineError error={toolMutation.error} fallback={t("errors.requestFailed")} />

          <div className="form-actions">
            <button
              type="button"
              className="button button-ghost"
              onClick={() => setToolDraft((current) => [...current, { tool_id: "", tool_revision_id: null }])}
              disabled={toolList.length === 0}
              title={toolList.length === 0 ? t("agents.noToolsHint") : undefined}
            >
              {t("agents.addBinding")}
            </button>
            {toolList.length === 0 && (
              <Link className="button button-ghost" href="/tools">
                {t("agents.goCreateTool")}
              </Link>
            )}
            <button
              type="button"
              className="button button-primary"
              onClick={() => void saveToolBindings()}
              disabled={toolMutation.pending || cannotPublish}
            >
              {t("agents.saveBindings")}
            </button>
          </div>
        </Panel>
      )}

      {tab === "runtime" && loadedAgent && (
        <Panel ariaLabel={t("agents.tab.runtime")} title={t("agents.tab.runtime")}>
          <p className="state-hint">{t("agents.runtimeHint")}</p>
          <form className="eval-form" onSubmit={saveRuntime} noValidate>
            <div className="form-grid">
              <label>
                {t("agents.maxSteps")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_steps}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_steps: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.maxToolCalls")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_tool_calls}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_tool_calls: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.maxIdenticalCalls")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_identical_calls}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_identical_calls: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.maxParallelReads")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_parallel_reads}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_parallel_reads: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.reservedOutputTokens")}
                <input
                  type="number"
                  min="1"
                  value={runtime.reserved_output_tokens}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, reserved_output_tokens: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.maxRetrievalTokens")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_retrieval_tokens}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_retrieval_tokens: event.target.value }))
                  }
                />
              </label>
              <label>
                {t("agents.maxToolResultTokens")}
                <input
                  type="number"
                  min="1"
                  value={runtime.max_tool_result_tokens}
                  onChange={(event) =>
                    setRuntime((current) => ({ ...current, max_tool_result_tokens: event.target.value }))
                  }
                />
              </label>
            </div>
            <p className="state-hint">{t("agents.runtimeOmitHint")}</p>
            <h3>{t("agents.memoryTitle")}</h3>
            <p className="state-hint">{t("agents.memoryHint")}</p>
            <div className="form-grid">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={memory.thread_history_search}
                  onChange={(event) =>
                    setMemory((current) => ({
                      ...current,
                      thread_history_search: event.target.checked,
                    }))
                  }
                />
                {t("agents.memoryThreadSearch")}
              </label>
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={memory.long_term_memory}
                  onChange={(event) =>
                    setMemory((current) => ({ ...current, long_term_memory: event.target.checked }))
                  }
                />
                {t("agents.memoryLongTerm")}
              </label>
              {memory.long_term_memory && (
                <p className="state-hint">{t("agents.memoryPrivate")}</p>
              )}
            </div>
            <label>
              {memorySelectionCopy.label}
              <Select
                value={memory.selection_policy}
                onChange={(value) =>
                  setMemory((current) => ({
                    ...current,
                    selection_policy:
                      value === "lexical_overlap_v1" || value === "hybrid_v1" ? value : "",
                  }))
                }
                disabled={agentMutation.pending || cannotPublish}
                options={[
                  { value: "", label: memorySelectionCopy.legacy },
                  { value: "hybrid_v1", label: locale === "zh-CN" ? "混合召回" : "Hybrid retrieval" },
                  {
                    value: "lexical_overlap_v1",
                    label: memorySelectionCopy.lexical,
                  },
                ]}
              />
              {memory.selection_policy !== "hybrid_v1" && <span className="state-hint">{memorySelectionCopy.hint}</span>}
            </label>
            {!memoryDraftValidation.valid && (
              <p className="inline-error" role="alert">
                {memorySelectionCopy.requiresLongTerm}
              </p>
            )}
            <p className="state-hint">{t("agents.memoryThreadSearchHint")}</p>
            <ContextPolicyEditor
              draft={contextPolicy}
              validation={contextPolicyValidation}
              disabled={agentMutation.pending || cannotPublish}
              hasExistingPolicy={hasExistingContextPolicy}
              hasDependentPolicies={hasContextPolicyDependents(currentRuntimeConfig)}
              runtimeHasSummaryPolicy={currentRuntimeConfig.summary_policy != null}
              publishedPolicy={latestPublishedContext?.policy ?? null}
              publishedVersionNumber={latestPublishedContext?.version.version_number ?? null}
              preflightPolicy={preflightContextPolicy}
              onChange={setContextPolicy}
            />
            {!runtimeValuesValid && (
              <p className="state-hint">{t("agents.runtimeInvalid")}</p>
            )}
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={
                  agentMutation.pending ||
                  cannotPublish ||
                  !runtimeValuesValid ||
                  !memoryDraftValidation.valid ||
                  !contextPolicyValidation.valid ||
                  contextPolicyClearBlocked
                }
              >
                {t("common.save")}
              </button>
            </div>
          </form>
        </Panel>
      )}

      {tab === "memories" && !canReview && <WorkspaceAccessNotice denied="agents.noPermissionHint" />}
      {reviewing && (
        <Panel ariaLabel={t("agents.tab.memories")} title={t("agents.tab.memories")}>
          <p className="state-hint">{t("agents.memory.hint")}</p>
          <p className="state-hint">{t("agents.memory.priority")}</p>
          {!memory.long_term_memory && <p className="state-hint">{t("agents.memory.disabledHint")}</p>}

          {reviewScope !== "shared" && <form
            className="eval-form"
            onSubmit={async (event) => {
              event.preventDefault();
              const trimmed = newMemoryContent.trim();
              if (trimmed.length < 8 || memoryMutation.pending) return;
              const created = await memoryMutation.run((auth) =>
                createAgentMemory(auth, agentId, {
                  content: trimmed,
                  kind: newMemoryKind,
                }),
              );
              if (created) {
                setNewMemoryContent("");
                setMemoryOffset(0);
                memories.reload();
              }
            }}
            noValidate
          >
            <p className="eval-form-title">{t("agents.memory.addTitle")}</p>
            <div className="form-grid">
              <label>
                {t("agents.memory.content")}
                <input
                  value={newMemoryContent}
                  maxLength={400}
                  placeholder={t("agents.memory.addPlaceholder")}
                  onChange={(event) => setNewMemoryContent(event.target.value)}
                  disabled={memoryMutation.pending}
                />
              </label>
              <label>
                {t("agents.memory.kindColumn")}
                <Select
                  value={newMemoryKind}
                  onChange={(next) => setNewMemoryKind(next as AgentMemoryKind)}
                  disabled={memoryMutation.pending}
                  options={[
                    { value: "PREFERENCE", label: t("agents.memory.kind.PREFERENCE") },
                    { value: "FACT", label: t("agents.memory.kind.FACT") },
                    { value: "DECISION", label: t("agents.memory.kind.DECISION") },
                    { value: "CONSTRAINT", label: t("agents.memory.kind.CONSTRAINT") },
                  ]}
                />
              </label>
            </div>
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={memoryMutation.pending || newMemoryContent.trim().length < 8}
              >
                {memoryMutation.pending ? t("agents.memory.adding") : t("agents.memory.addAction")}
              </button>
            </div>
          </form>}

          <div className="form-grid">
            <label>
              {t("agents.memoryScope")}
              <Select
                value={reviewScope}
                onChange={(next) => {
                  setReviewScope(next as AgentMemoryScope);
                  setMemoryOffset(0);
                }}
                options={[
                  { value: "private", label: t("agents.memoryPrivate") },
                  { value: "shared", label: t("agents.memoryShared") },
                  { value: "all", label: t("agents.memory.allScopes") },
                ]}
              />
            </label>
            <label>
              {t("agents.memory.search")}
              <input
                type="search"
                value={memoryQueryInput}
                maxLength={MEMORY_SEARCH_MAX_LENGTH}
                placeholder={t("agents.memory.searchPlaceholder")}
                onChange={(event) => setMemoryQueryInput(event.target.value)}
              />
            </label>
            <label>
              {t("agents.memory.statusFilter")}
              <Select
                value={memoryStatus}
                onChange={(next) => {
                  setMemoryStatus(next as AgentMemoryStatus | "");
                  setMemoryOffset(0);
                }}
                placeholder={t("agents.memory.statusAll")}
                options={[
                  { value: "ACTIVE", label: t("agents.memory.status.ACTIVE") },
                  { value: "SUPERSEDED", label: t("agents.memory.status.SUPERSEDED") },
                  { value: "INVALIDATED", label: t("agents.memory.status.INVALIDATED") },
                ]}
              />
            </label>
            <label>
              {t("agents.memory.kindFilter")}
              <Select
                value={memoryKind}
                onChange={(next) => {
                  setMemoryKind(next as AgentMemoryKind | "");
                  setMemoryOffset(0);
                }}
                placeholder={t("agents.memory.kindAll")}
                options={[
                  { value: "FACT", label: t("agents.memory.kind.FACT") },
                  { value: "PREFERENCE", label: t("agents.memory.kind.PREFERENCE") },
                  { value: "DECISION", label: t("agents.memory.kind.DECISION") },
                  { value: "CONSTRAINT", label: t("agents.memory.kind.CONSTRAINT") },
                ]}
              />
            </label>
          </div>
          {memoryFiltered && (
            <div className="form-actions">
              <button
                type="button"
                className="button button-ghost"
                onClick={() => {
                  setReviewScope("private");
                  setMemoryStatus("");
                  setMemoryKind("");
                  setMemoryQueryInput("");
                  setMemoryQuery("");
                  setMemoryOffset(0);
                }}
              >
                {t("agents.memory.clearFilters")}
              </button>
            </div>
          )}

          {writeDenied && memoryMutation.error ? (
            <ErrorState code={memoryMutation.error.code} message={memoryMutation.error.message}
              onRetry={memoryMutation.clearError} />
          ) : <InlineError error={memoryMutation.error} fallback={t("errors.requestFailed")} />}
          {memories.error && (
            <ErrorState
              code={memories.error.code}
              message={memories.error.message || t("errors.loadMemories")}
              hint={errorHintKey(memories.error) ? t(errorHintKey(memories.error)!) : undefined}
              onRetry={memories.reload}
            />
          )}
          {memories.loading && !memories.error && <LoadingState />}
          {page && page.total === 0 && (
            // "Nothing matched" and "nothing learned yet" need different
            // answers: one is a filter to widen, the other is a run to make.
            <EmptyState
              title={memoryFiltered ? t("agents.memory.noMatches") : t("agents.memory.empty")}
              hint={memoryFiltered ? t("agents.memory.noMatchesHint") : t("agents.memory.emptyHint")}
            />
          )}

          {memoryList.length > 0 && (
            <>
              <div className="data-table">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">{t("agents.memory.content")}</th>
                      <th scope="col">{t("agents.memory.kindColumn")}</th>
                      <th scope="col">{t("agents.memory.statusColumn")}</th>
                      <th scope="col">{t("agents.memory.salience")}</th>
                      <th scope="col">{t("agents.memory.lastUsed")}</th>
                      <th scope="col">{t("agents.memory.source")}</th>
                      <th scope="col">{t("common.actions")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {memoryList.map((item) => (
                      <tr key={item.id}>
                        <td className="memory-content" data-label={t("agents.memory.content")}>
                          {item.content}
                          <small className="state-hint">{t(item.owner_user_id ? "agents.memoryPrivate" : "agents.memoryShared")}</small>
                        </td>
                        <td data-label={t("agents.memory.kindColumn")}>
                          {t(MEMORY_KIND_LABEL[item.kind])}
                        </td>
                        <td data-label={t("agents.memory.statusColumn")}>
                          <StatusBadge
                            status={item.status}
                            label={t(MEMORY_STATUS_LABEL[item.status])}
                            tone={MEMORY_STATUS_TONE[item.status]}
                          />
                        </td>
                        <td data-label={t("agents.memory.salience")}>{item.salience}</td>
                        <td data-label={t("agents.memory.lastUsed")}>
                          {item.last_used_at ? formatDateTime(item.last_used_at) : "—"}
                        </td>
                        <td data-label={t("agents.memory.source")}>
                          {/* The run that taught it. This is the whole point of
                              keeping provenance: "why does it think that". */}
                          {!item.owner_user_id ? "—" : item.source_run_id ? (
                            <Link href={`/runs/${item.source_run_id}`}>
                              {t("agents.memory.viewRun")}
                            </Link>
                          ) : (
                            t("agents.memory.manualSource")
                          )}
                        </td>
                        <td data-label={t("common.actions")}>
                          {!item.owner_user_id ? t("agents.memory.readOnly") : item.status === "INVALIDATED" ? (
                            <button
                              type="button"
                              className="button button-ghost"
                              disabled={memoryMutation.pending}
                              onClick={() => overrideMemory(item.id, "REACTIVATE")}
                            >
                              {t("agents.memory.reactivate")}
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="button button-ghost"
                              disabled={memoryMutation.pending || item.status === "SUPERSEDED"}
                              onClick={() => overrideMemory(item.id, "INVALIDATE")}
                            >
                              {t("agents.memory.invalidate")}
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="form-actions">
                <button
                  type="button"
                  className="button button-ghost"
                  disabled={memoryOffset === 0}
                  onClick={() => setMemoryOffset((current) => Math.max(0, current - MEMORY_PAGE_SIZE))}
                >
                  {t("agents.memory.previous")}
                </button>
                <button
                  type="button"
                  className="button button-ghost"
                  disabled={memoryOffset + memoryList.length >= memoryTotal}
                  onClick={() => setMemoryOffset((current) => current + MEMORY_PAGE_SIZE)}
                >
                  {t("agents.memory.next")}
                </button>
                <span className="state-hint">
                  {t("agents.memory.range", {
                    from: String(memoryOffset + 1),
                    to: String(memoryOffset + memoryList.length),
                    total: String(memoryTotal),
                  })}
                </span>
              </div>
            </>
          )}
        </Panel>
      )}

      {tab === "versions" && (
        <>
        <AgentReleasePanel key={scope} agentId={agentId} versions={versionList} />
        <Panel ariaLabel={t("agents.tab.versions")} title={t("agents.tab.versions")}>
          {versions.error && (
            <ErrorState
              code={versions.error.code}
              message={versions.error.message || t("errors.loadVersions")}
              hint={errorHintKey(versions.error) ? t(errorHintKey(versions.error)!) : undefined}
              onRetry={versions.reload}
            />
          )}
          {versions.loading && !versions.error && <LoadingState />}
          {versions.loaded && !versions.error && versionList.length === 0 && (
            <EmptyState title={t("agents.noVersions")} hint={t("agents.noVersionsHint")} />
          )}

          {versionList.length > 0 && (
            <div className="data-table">
              <table>
                <thead>
                  <tr>
                    <th scope="col">{t("agents.version")}</th>
                    <th scope="col">{t("common.technicalDetails")}</th>
                    <th scope="col">{t("agents.schemaVersion")}</th>
                    <th scope="col">{t("common.created")}</th>
                    <th scope="col">{t("agents.playground.run")}</th>
                    <th scope="col">{t("agents.versionDiff.entry")}</th>
                  </tr>
                </thead>
                <tbody>
                  {versionList.map((version) => {
                    const previousVersion = versionList
                      .filter((candidate) => candidate.version_number < version.version_number)
                      .sort((left, right) => right.version_number - left.version_number)[0];
                    return (
                      <tr key={version.id}>
                        <td data-label={t("agents.version")}>
                          <Link href={`/agents/${agentId}/versions/${version.id}`}>
                            v{version.version_number}
                          </Link>
                        </td>
                        <td data-label={t("common.technicalDetails")}>
                          <TechnicalDetails value={{ resolved_spec_hash: version.resolved_spec_hash }} />
                        </td>
                        <td data-label={t("agents.schemaVersion")}>{version.spec_schema_version}</td>
                        <td data-label={t("common.created")}>{formatDateTime(version.created_at)}</td>
                        <td data-label={t("agents.playground.run")}>
                          <Link href={`/agents/${agentId}/playground?version=${encodeURIComponent(version.id)}`}>
                            {t("agents.playground.run")}
                          </Link>
                        </td>
                        <td data-label={t("agents.versionDiff.entry")}>
                          {previousVersion ? (
                            <Link
                              href={`/agents/${agentId}/versions/compare?left=${encodeURIComponent(previousVersion.id)}&right=${encodeURIComponent(version.id)}`}
                            >
                              {t("agents.versionDiff.comparePrevious")}
                            </Link>
                          ) : "—"}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
        </>
      )}
      </div>
    </div>
  );
}

/**
 * One knowledge binding. Snapshots are only offered — and only ever
 * submitted — while the row is PINNED.
 */
function KnowledgeBindingRow({
  binding,
  bases,
  onChange,
  onRemove,
}: {
  binding: AgentKnowledgeBinding;
  bases: KnowledgeBase[];
  onChange: (next: AgentKnowledgeBinding) => void;
  onRemove: () => void;
}) {
  const { t, formatDateTime, formatNumber } = useI18n();
  const { workspaceId } = useFrontendSession();
  const knowledgeBaseId = binding.knowledge_base_id;
  const pinned = binding.binding_mode === "PINNED";

  const load = useCallback(
    (auth: AuthInput) => listSnapshots(auth, knowledgeBaseId),
    [knowledgeBaseId],
  );
  const snapshots = useWorkspaceData<KnowledgeSnapshot[]>(
    load,
    `kb-snapshots:${workspaceId}:${knowledgeBaseId}`,
    { enabled: pinned && Boolean(knowledgeBaseId) },
  );
  const snapshotList = snapshots.data ?? [];

  return (
    <div className="binding-row">
      <label>
        {t("agents.knowledgeBase")}
        <Select
          value={knowledgeBaseId}
          onChange={(next) => onChange({ ...binding, knowledge_base_id: next, snapshot_id: null })}
          placeholder={t("agents.selectKnowledgeBase")}
          options={bases.map((base) => ({ value: base.id, label: base.name }))}
        />
        {knowledgeBaseId && (
          <Link
            className="button button-ghost"
            href={`/knowledge/${encodeURIComponent(knowledgeBaseId)}`}
          >
            {t("agents.openKnowledgeBase")}
          </Link>
        )}
      </label>
      <label>
        {t("agents.bindingMode")}
        <Select
          value={binding.binding_mode}
          onChange={(next) => {
            const mode = next as KnowledgeBindingMode;
            onChange({ ...binding, binding_mode: mode, snapshot_id: mode === "PINNED" ? binding.snapshot_id : null });
          }}
          options={[
            { value: "LATEST", label: t("agents.bindingModeLatest") },
            { value: "PINNED", label: t("agents.bindingModePinned") },
          ]}
        />
      </label>
      {pinned ? (
        <label>
          {t("agents.snapshot")}
          <Select
            value={binding.snapshot_id ?? ""}
            onChange={(next) => onChange({ ...binding, snapshot_id: next || null })}
            placeholder={t("agents.selectSnapshot")}
            options={snapshotList.map((snapshot) => ({
              value: snapshot.id,
              label: `${formatDateTime(snapshot.created_at)} · ${formatNumber(snapshot.item_count)}`,
            }))}
          />
        </label>
      ) : (
        <span className="state-hint">{t("agents.latestResolves")}</span>
      )}
      <button type="button" className="button button-ghost" onClick={onRemove}>
        {t("common.remove")}
      </button>
      {pinned && <InlineError error={snapshots.error} fallback={t("errors.loadSnapshots")} />}
      {pinned && binding.snapshot_id && <SnapshotPreview knowledgeBaseId={knowledgeBaseId} snapshotId={binding.snapshot_id} />}
    </div>
  );
}

/** One tool binding. "Latest" submits `tool_revision_id: null`. */
function ToolBindingRow({
  binding,
  tools,
  onChange,
  onRemove,
}: {
  binding: AgentToolBinding;
  tools: Tool[];
  onChange: (next: AgentToolBinding) => void;
  onRemove: () => void;
}) {
  const { t } = useI18n();
  const { workspaceId } = useFrontendSession();
  const toolId = binding.tool_id;

  const load = useCallback((auth: AuthInput) => listToolRevisions(auth, toolId), [toolId]);
  const revisions = useWorkspaceData<ToolRevision[]>(load, `tool-revisions:${workspaceId}:${toolId}`, {
    enabled: Boolean(toolId),
  });
  const revisionList = revisions.data ?? [];

  return (
    <div className="binding-row">
      <label>
        {t("agents.tool")}
        <Select
          value={toolId}
          onChange={(next) => onChange({ tool_id: next, tool_revision_id: null })}
          placeholder={t("agents.selectTool")}
          options={tools.map((tool) => ({ value: tool.id, label: tool.name }))}
        />
      </label>
      <label>
        {t("agents.revision")}
        <Select
          value={binding.tool_revision_id ?? ""}
          onChange={(next) => onChange({ ...binding, tool_revision_id: next || null })}
          options={[
            { value: "", label: t("agents.latestRevision") },
            ...revisionList.map((revision) => ({
              value: revision.id,
              label: `#${revision.revision_number}`,
            })),
          ]}
        />
      </label>
      <span className="state-hint">
        {binding.tool_revision_id ? t("agents.pinnedRevision") : t("agents.latestResolves")}
      </span>
      <button type="button" className="button button-ghost" onClick={onRemove}>
        {t("common.remove")}
      </button>
    </div>
  );
}
