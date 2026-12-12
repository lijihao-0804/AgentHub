"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type CSSProperties, type FormEvent, type PointerEvent } from "react";

import Icon, { type IconName } from "@/components/ui/icon";
import { moveGlassHighlight } from "@/components/ui/glass-highlight";
import StatusBadge from "@/components/ui/status-badge";
import { SessionRequired } from "@/components/ui/states";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";
import type { MessageKey } from "@/i18n/messages";
import type { Locale } from "@/i18n/types";
import { listAgents } from "@/lib/api/agents";
import { listApprovals } from "@/lib/api/approvals";
import { listKnowledgeBases } from "@/lib/api/knowledge";
import { listRuns, type RunListItem } from "@/lib/api/runs";
import { listTools } from "@/lib/api/tools";

type HomeApplication = {
  href: string;
  icon: IconName;
  titleKey: MessageKey;
  prompt: Record<Locale, string>;
  summary: Record<Locale, string>;
};

type HomeCopy = {
  dashboard: string;
  launchTitle: string;
  taskLabel: string;
  destination: string;
  start: string;
  pulseTitle: string;
  agents: string;
  knowledge: string;
  tools: string;
  approvals: string;
  unavailable: string;
  refresh: string;
  partialError: string;
  recentTitle: string;
  runTitle: string;
  viewRuns: string;
  noRuns: string;
  runsUnavailable: string;
  openPlayground: string;
  loading: string;
};

const COPY: Record<Locale, HomeCopy> = {
  "en-US": {
    dashboard: "Operations dashboard",
    launchTitle: "Start a task",
    taskLabel: "Task",
    destination: "Run with",
    start: "Continue",
    pulseTitle: "In this workspace",
    agents: "Agents",
    knowledge: "Knowledge bases",
    tools: "Tools",
    approvals: "Pending approvals",
    unavailable: "Unavailable",
    refresh: "Refresh",
    partialError: "Some data couldn’t load. Refresh to retry.",
    recentTitle: "Recent runs",
    runTitle: "Agent run",
    viewRuns: "View all runs",
    noRuns: "No runs yet",
    runsUnavailable: "Recent runs unavailable",
    openPlayground: "Test retrieval",
    loading: "Loading…",
  },
  "zh-CN": {
    dashboard: "运营仪表板",
    launchTitle: "发起任务",
    taskLabel: "任务",
    destination: "使用应用",
    start: "继续",
    pulseTitle: "工作区一览",
    agents: "智能体",
    knowledge: "知识库",
    tools: "工具",
    approvals: "待审批",
    unavailable: "暂不可用",
    refresh: "刷新",
    partialError: "部分数据加载失败，请刷新。",
    recentTitle: "最近运行",
    runTitle: "智能体运行",
    viewRuns: "查看全部运行",
    noRuns: "暂无运行",
    runsUnavailable: "最近运行暂时无法加载。",
    openPlayground: "测试检索",
    loading: "加载中…",
  },
};

const APPLICATIONS: HomeApplication[] = [
  {
    href: "/research",
    icon: "research",
    titleKey: "home.applications.research.title",
    prompt: { "en-US": "Compare studies on a topic…", "zh-CN": "比较某个主题的研究…" },
    summary: { "en-US": "Find papers and organize evidence.", "zh-CN": "检索文献，整理证据。" },
  },
  {
    href: "/incidents",
    icon: "incidents",
    titleKey: "home.applications.incidents.title",
    prompt: { "en-US": "Describe the symptom or affected service…", "zh-CN": "描述故障现象或受影响的服务…" },
    summary: { "en-US": "Trace alerts, logs and deployments.", "zh-CN": "关联告警、日志和部署。" },
  },
  {
    href: "/analytics",
    icon: "analytics",
    titleKey: "home.applications.analytics.title",
    prompt: { "en-US": "Ask a question about your data…", "zh-CN": "提出一个数据问题…" },
    summary: { "en-US": "Explore metrics with read-only queries.", "zh-CN": "用只读查询分析指标。" },
  },
  {
    href: "/support",
    icon: "support",
    titleKey: "home.applications.support.title",
    prompt: { "en-US": "Describe the customer’s issue…", "zh-CN": "描述客户遇到的问题…" },
    summary: { "en-US": "Check policy, prepare a reply or hand off.", "zh-CN": "核对政策，拟定回复或转交。" },
  },
];

type HomeWorkspaceData = {
  agentCount: number | null;
  knowledgeCount: number | null;
  toolCount: number | null;
  pendingApprovalCount: number | null;
  recentRuns: RunListItem[] | null;
};

const EMPTY_WORKSPACE_DATA: HomeWorkspaceData = {
  agentCount: null,
  knowledgeCount: null,
  toolCount: null,
  pendingApprovalCount: null,
  recentRuns: null,
};

function settledValue<T>(result: PromiseSettledResult<T>): T | null {
  return result.status === "fulfilled" ? result.value : null;
}

function displayCount(value: number | null, fallback: string, formatCount: (value: number) => string): string {
  return value === null ? fallback : formatCount(value);
}

export default function HomeWorkbench() {
  const { sessionId, workspaceId } = useFrontendSession();
  return <HomeWorkbenchContent key={`${sessionId}:${workspaceId}`} />;
}

function HomeWorkbenchContent() {
  const { t, locale, statusLabel, errorText, formatCount, formatRelativeTime, formatDateTime } = useI18n();
  const { connected, workspaceId, accessToken, sessionId, queueTaskDraft } = useFrontendSession();
  const router = useRouter();
  const copy = COPY[locale];
  const [draft, setDraft] = useState("");
  const [appIndex, setAppIndex] = useState(0);
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const drag = useRef<{ pointerId: number; x: number; y: number; captured: boolean } | null>(null);
  const application = APPLICATIONS[appIndex];
  const lensIndex = dragIndex ?? appIndex;
  const [data, setData] = useState<HomeWorkspaceData>(EMPTY_WORKSPACE_DATA);
  const [loading, setLoading] = useState(false);
  const [hasLoaded, setHasLoaded] = useState(false);
  const [partialError, setPartialError] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const generationRef = useRef(0);

  useEffect(() => {
    if (!connected || !workspaceId || !accessToken) {
      setData(EMPTY_WORKSPACE_DATA);
      setPartialError(false);
      setLoading(false);
      setHasLoaded(false);
      return;
    }
    const generation = (generationRef.current += 1);
    let active = true;
    setLoading(true);
    setPartialError(false);
    const input = { workspaceId, accessToken };
    Promise.allSettled([
      listAgents(input),
      listKnowledgeBases(input),
      listTools(input),
      listApprovals(workspaceId, accessToken, { decision: "PENDING", limit: 1, offset: 0 }),
      listRuns({ ...input, limit: 5 }),
    ]).then((results) => {
      if (!active || generationRef.current !== generation) return;
      const agents = settledValue(results[0]);
      const knowledge = settledValue(results[1]);
      const tools = settledValue(results[2]);
      const approvals = settledValue(results[3]);
      const runs = settledValue(results[4]);
      setData({
        agentCount: agents?.length ?? null,
        knowledgeCount: knowledge?.length ?? null,
        toolCount: tools?.length ?? null,
        pendingApprovalCount: approvals?.total ?? null,
        recentRuns: runs?.items ?? null,
      });
      setPartialError(results.some((result) => result.status === "rejected"));
      setHasLoaded(true);
      setLoading(false);
    });
    return () => {
      active = false;
    };
  }, [connected, workspaceId, accessToken, sessionId, reloadToken]);

  function startTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    queueTaskDraft(application.href, draft.trim());
    router.push(application.href);
  }

  function dragLens(event: PointerEvent<HTMLFieldSetElement>) {
    const gesture = drag.current;
    if (!gesture || gesture.pointerId !== event.pointerId || !event.buttons) return;
    if (!gesture.captured) {
      if (Math.hypot(event.clientX - gesture.x, event.clientY - gesture.y) < 6) return;
      event.currentTarget.setPointerCapture(event.pointerId);
      gesture.captured = true;
    }
    const option = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>("[data-app-option]");
    if (option && event.currentTarget.contains(option)) setDragIndex(Number(option.dataset.appOption));
  }

  function releaseLens(event: PointerEvent<HTMLFieldSetElement>) {
    if (event.pointerId !== drag.current?.pointerId) return;
    const target = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>("[data-app-option]");
    if (drag.current.captured && target && event.currentTarget.contains(target)) {
      const next = Number(target.dataset.appOption);
      setAppIndex(next);
      target.querySelector("input")?.focus({ preventScroll: true });
    }
    drag.current = null;
    setDragIndex(null);
  }

  if (!connected) {
    return (
      <div className="page home-page">
        <header className="home-page-head">
          <h1>{t("nav.home")}</h1>
        </header>
        <SessionRequired contextKey="session.context.dashboard" />
      </div>
    );
  }

  const recentRuns = data.recentRuns;
  const pendingApprovals = data.pendingApprovalCount;
  const unknownCountLabel = !hasLoaded ? "…" : copy.unavailable;

  return (
    <div className="page home-page">
      <header className="home-page-head">
        <h1>{t("nav.home")}</h1>
      </header>

      <div className="home-workspace-layout">
        <section className="home-launch" aria-labelledby="home-launch-title" onPointerMove={moveGlassHighlight}>
          <div className="home-launch-intro">
            <h2 id="home-launch-title">{copy.launchTitle}</h2>
            <div className="home-app-preview" key={application.href}>
              <span className="home-app-emblem"><Icon name={application.icon} size={36} /></span>
              <div>
                <strong>{t(application.titleKey)}</strong>
                <p id="home-app-summary">{application.summary[locale]}</p>
              </div>
            </div>
          </div>
          <form className="home-task-form" onSubmit={startTask}>
            <label className="home-task-field">
              <span className="sr-only">{copy.taskLabel}</span>
              <textarea rows={3} maxLength={32000} aria-keyshortcuts="Control+Enter Meta+Enter" aria-describedby="home-app-summary"
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                placeholder={application.prompt[locale]}
                onKeyDown={(event) => {
                  if (!event.nativeEvent.isComposing && event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
                    event.preventDefault();
                    event.currentTarget.form?.requestSubmit();
                  }
                }}
              />
            </label>
            <fieldset
              className="home-workflow-options"
              data-dragging={dragIndex !== null || undefined}
              onPointerDown={(event) => {
                if (event.pointerType !== "mouse" || event.button !== 0 || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
                drag.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, captured: false };
              }}
              onPointerMove={dragLens}
              onPointerUp={releaseLens}
              onPointerLeave={() => { if (!drag.current?.captured) drag.current = null; }}
              onLostPointerCapture={() => { drag.current = null; setDragIndex(null); }}
            >
              <legend className="sr-only">{copy.destination}</legend>
              <div className="home-workflow-track" style={{
                "--lens-column": lensIndex,
                "--lens-mobile-column": lensIndex % 2,
                "--lens-row": Math.floor(lensIndex / 2),
              } as CSSProperties}>
                <span className="home-workflow-lens" aria-hidden="true" />
                {APPLICATIONS.map((item, index) => (
                  <label key={item.href} data-app-option={index}>
                    <input type="radio" name="workflow" value={item.href}
                      checked={appIndex === index} onChange={() => setAppIndex(index)} />
                    <span><Icon name={item.icon} size={16} />{t(item.titleKey)}</span>
                  </label>
                ))}
              </div>
            </fieldset>
            <div className="home-task-controls">
              <kbd aria-hidden="true">Ctrl / ⌘ ↵</kbd>
              <button type="submit" className="button button-primary">
                {copy.start}
                <Icon name="arrowRight" size={16} />
              </button>
            </div>
          </form>
        </section>

        <section className="home-recent" aria-labelledby="home-recent-title">
          <div className="home-section-heading">
            <h2 id="home-recent-title">{copy.recentTitle}</h2>
            <Link className="home-text-link" href="/runs">{copy.viewRuns}</Link>
          </div>
          {recentRuns === null ? (
            <div className="home-inline-state">
              <span>{!hasLoaded || loading ? copy.loading : copy.runsUnavailable}</span>
            </div>
          ) : recentRuns.length === 0 ? (
            <div className="home-inline-state">
              <span className="state-title">{copy.noRuns}</span>
            </div>
          ) : (
            <ol className="home-run-list">
              {recentRuns.map((run) => (
                <li key={run.id}>
                  <Link className="home-run-row" href={`/runs/${encodeURIComponent(run.id)}`}>
                    <span className="home-run-main">
                      <strong>{copy.runTitle}</strong>
                      <span>v{run.agent_version_number}</span>
                    </span>
                    <StatusBadge status={run.status} />
                    <time className="home-run-time" dateTime={run.started_at || run.created_at} title={formatDateTime(run.started_at || run.created_at)}>
                      {formatRelativeTime(run.started_at || run.created_at)}
                    </time>
                    {run.failure_code && (
                      <span className="home-run-result">
                        {errorText(run.failure_code, statusLabel(run.status))}
                      </span>
                    )}
                  </Link>
                </li>
              ))}
            </ol>
          )}
        </section>
        <aside className="home-pulse" aria-labelledby="home-pulse-title" aria-busy={loading}>
          <div className="home-section-heading">
            <h2 id="home-pulse-title">{copy.pulseTitle}</h2>
            <button
              type="button"
              className="home-icon-button"
              onClick={() => setReloadToken((value) => value + 1)}
              disabled={loading}
              title={copy.refresh}
              aria-label={copy.refresh}
            >
              <Icon name="refresh" size={16} />
            </button>
          </div>
          <div className="home-pulse-grid">
            <Link href="/agents" className="home-pulse-item">
              <span className="home-pulse-label"><Icon name="agents" size={16} />{copy.agents}</span>
              <strong>{displayCount(data.agentCount, unknownCountLabel, formatCount)}</strong>
            </Link>
            <Link href="/knowledge" className="home-pulse-item">
              <span className="home-pulse-label"><Icon name="knowledge" size={16} />{copy.knowledge}</span>
              <strong>{displayCount(data.knowledgeCount, unknownCountLabel, formatCount)}</strong>
            </Link>
            <Link href="/tools" className="home-pulse-item">
              <span className="home-pulse-label"><Icon name="tools" size={16} />{copy.tools}</span>
              <strong>{displayCount(data.toolCount, unknownCountLabel, formatCount)}</strong>
            </Link>
            <Link
              href="/approvals"
              className={`home-pulse-item${pendingApprovals && pendingApprovals > 0 ? " is-attention" : ""}`}
            >
              <span className="home-pulse-label"><Icon name="approvals" size={16} />{copy.approvals}</span>
              <strong>{displayCount(pendingApprovals, unknownCountLabel, formatCount)}</strong>
            </Link>
          </div>
          {partialError && <p className="home-data-note is-warning">{copy.partialError}</p>}
          <div className="home-directory-links">
            <Link className="home-text-link" href="/dashboard">{copy.dashboard}</Link>
            <Link className="home-text-link" href="/knowledge/playground">{copy.openPlayground}</Link>
          </div>
        </aside>

      </div>
    </div>
  );
}
