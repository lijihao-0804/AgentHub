"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type CSSProperties, type KeyboardEvent } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import MetricCard from "@/components/ui/metric-card";
import { moveGlassHighlight } from "@/components/ui/glass-highlight";
import Select from "@/components/ui/select";
import TechnicalDetails from "@/components/ui/technical-details";
import StatusBadge from "@/components/ui/status-badge";
import { EmptyState, ErrorState, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, errorHintKey, toApiError } from "@/lib/api/client";
import {
  AgentVersionBreakdown,
  FailureAnalytics,
  getAgentVersionBreakdown,
  getObservabilityFailures,
  getObservabilitySummary,
  getObservabilityTimeseries,
  ObservabilitySummary,
  TimeseriesResponse,
} from "@/lib/api/observability";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";

type QueryState = { from?: string; to?: string };

/** Category → token color: approval issues read as process, model issues as
 * upstream, knowledge as configuration; everything else stays danger. The
 * backend's category set lives in packages/observability/runs.py. */
const FAILURE_CATEGORY_TONES: Record<string, string> = {
  APPROVAL: "var(--attention)",
  MODEL: "var(--info)",
  KNOWLEDGE: "var(--accent)",
  TOOL: "var(--warning)",
  ACTION: "var(--warning)",
  "AUTH/TENANT": "var(--danger)",
  RUNTIME: "var(--danger)",
};

function failureCategoryTone(category: string): string {
  return FAILURE_CATEGORY_TONES[category] ?? "var(--danger)";
}

function queryForDays(days: number): QueryState {
  const to = new Date();
  const from = new Date(to.getTime() - days * 24 * 60 * 60 * 1000);
  return { from: from.toISOString(), to: to.toISOString() };
}

const WINDOW_OPTIONS = [
  { value: "1", labelKey: "dashboard.windows.d1" },
  { value: "7", labelKey: "dashboard.windows.d7" },
  { value: "30", labelKey: "dashboard.windows.d30" },
  { value: "90", labelKey: "dashboard.windows.d90" },
] as const;

/** Poll cadence for the live ops cards while runs are in flight. */
const DASHBOARD_POLL_MS = 5000;

/**
 * Status chips for count distributions. A state that never happened carries
 * no information, so zero entries are dropped and an all-zero group renders
 * nothing at all.
 */
function CountChips({ entries }: { entries: readonly (readonly [string, number, string])[] }) {
  const visible = entries.filter(([, count]) => count > 0);
  if (visible.length === 0) return null;
  return (
    <div className="approval-chips">
      {visible.map(([status, , label]) => (
        <StatusBadge key={status} status={status} label={label} />
      ))}
    </div>
  );
}

function windowFromUrl(): string {
  if (typeof window === "undefined") return "7";
  const param = new URLSearchParams(window.location.search).get("days") ?? "7";
  return WINDOW_OPTIONS.some((option) => option.value === param) ? param : "7";
}

export default function DashboardPage() {
  const {
    t,
    statusLabel,
    failureCategoryLabel,
    formatNumber,
    formatDateTime,
    formatCount,
    formatDurationMs,
    formatPercent,
    formatCurrencyAmount,
    errorText,
  } = useI18n();
  const { workspaceId, accessToken, connected } = useFrontendSession();
  // null until the URL has been read, so a deep link such as /dashboard?days=30
  // configures the window before the first load fires.
  const [days, setDays] = useState<string | null>(null);
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [failures, setFailures] = useState<FailureAnalytics | null>(null);
  const [timeseries, setTimeseries] = useState<TimeseriesResponse | null>(null);
  const [versions, setVersions] = useState<AgentVersionBreakdown | null>(null);
  const [selectedCategory, setSelectedCategory] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  /** Generation shared by the full load and failures-only reloads, so a poll
   * can never land on top of a newer drill-down (or vice versa). */
  const generationRef = useRef(0);
  /** Live drill-down selection; a full load must re-apply, not clear it. */
  const selectedCategoryRef = useRef<string | null>(null);
  /** True while a full load is on the wire, so polls cannot stack up. */
  const loadingRef = useRef(false);
  const load = useCallback(
    async (dayOverride?: string) => {
      if (!connected) return;
      const effectiveDays = dayOverride ?? days;
      if (!effectiveDays) return;
      const generation = (generationRef.current += 1);
      // The user's failure drill-down survives every refresh and poll: the
      // failures endpoint is re-pulled with the selected category instead of
      // being reset to "all categories".
      const category = selectedCategoryRef.current;
      setError(null);
      const window = queryForDays(Number(effectiveDays));
      loadingRef.current = true;
      setLoading(true);
      try {
        const input = { workspaceId, accessToken, ...window };
        const [nextSummary, nextTimeseries, nextFailures, nextVersions] = await Promise.all([
          getObservabilitySummary(input),
          getObservabilityTimeseries({ ...input, bucket: Number(effectiveDays) <= 1 ? "hour" : "day" }),
          getObservabilityFailures({ ...input, ...(category ? { category } : {}) }),
          getAgentVersionBreakdown(input),
        ]);
        if (generationRef.current !== generation) return;
        setSummary(nextSummary);
        setTimeseries(nextTimeseries);
        setFailures(nextFailures);
        setVersions(nextVersions);
        setSelectedCategory(category);
      } catch (caught) {
        if (generationRef.current !== generation) return;
        setError(toApiError(caught, ""));
      } finally {
        if (generationRef.current === generation) {
          loadingRef.current = false;
          setLoading(false);
        }
      }
    },
    [connected, workspaceId, accessToken, days],
  );

  /** Category drill-down re-pulls only the failures endpoint. */
  const loadFailures = useCallback(
    async (category: string | null) => {
      if (!connected) return;
      const generation = (generationRef.current += 1);
      selectedCategoryRef.current = category;
      const window = queryForDays(Number(days ?? "7"));
      try {
        const nextFailures = await getObservabilityFailures({
          workspaceId,
          accessToken,
          ...window,
          ...(category ? { category } : {}),
        });
        if (generationRef.current !== generation) return;
        setFailures(nextFailures);
        setSelectedCategory(category);
      } catch (caught) {
        if (generationRef.current !== generation) return;
        setError(toApiError(caught, ""));
      }
    },
    [connected, workspaceId, accessToken, days],
  );

  // Read the shared time window from the URL before the first load, and keep
  // the URL in sync afterwards so a view can be linked or reloaded.
  useEffect(() => {
    setDays(windowFromUrl());
  }, []);

  const changeDays = useCallback((nextDays: string) => {
    setDays(nextDays);
    const params = new URLSearchParams(window.location.search);
    params.set("days", nextDays);
    window.history.replaceState(null, "", `/dashboard?${params.toString()}`);
  }, []);

  useEffect(() => {
    if (connected && days !== null) void load();
  }, [connected, days, load]);

  const activeOps =
    summary !== null &&
    (summary.current.running_count > 0 ||
      summary.current.waiting_approval_count > 0 ||
      summary.current.needs_attention_count > 0);

  // Live ops must not need a manual refresh: poll while anything is in
  // flight, stop when the workspace is quiet, and skip hidden tabs.
  useEffect(() => {
    if (!connected || !activeOps || days === null) return;
    const interval = window.setInterval(() => {
      if (!document.hidden && !loadingRef.current) void load();
    }, DASHBOARD_POLL_MS);
    return () => window.clearInterval(interval);
  }, [connected, activeOps, days, load]);

  const hint = error ? errorHintKey(error) : null;

  if (!connected) {
    return (
      <div className="page dashboard-page operations-page operations-dashboard">
        <header className="page-header">
          <h1>{t("dashboard.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.dashboard" />
      </div>
    );
  }

  return (
    <div className="page dashboard-page operations-page operations-dashboard">
      <CatalogPageHeader
        title={t("dashboard.title")}
        actions={
          <div className="dashboard-window">
            <Select
              aria-label={t("dashboard.window")}
              value={days ?? "7"}
              onChange={changeDays}
              options={WINDOW_OPTIONS.map((option) => ({ value: option.value, label: t(option.labelKey) }))}
            />
          </div>
        }
      />

      {error && (
        <ErrorState
          code={error.code}
          message={error.message || t("errors.loadDashboard")}
          hint={hint ? t(hint) : undefined}
          onRetry={() => void load()}
        />
      )}
      {loading && !summary && <LoadingState />}

      {summary && (
        <>
          <div className="dashboard-readings">
            <section className="dashboard-period" aria-labelledby="dashboard-period-title" onPointerMove={moveGlassHighlight}>
              <h2 id="dashboard-period-title">{t("dashboard.period.title")}</h2>
              <div className="dashboard-period-priority">
                <MetricCard
                  label={t("dashboard.kpi.finishedRuns")}
                  value={formatCount(summary.finished_runs.denominator)}
                  href="/runs"
                />
                <MetricCard
                  label={t("dashboard.kpi.successRate")}
                  value={summary.success_rate.rate === null ? "—" : formatPercent(summary.success_rate.rate)}
                  hint={summary.success_rate.denominator === 0
                    ? t("dashboard.kpi.noCompleted")
                    : t("dashboard.kpi.successHint", {
                        numerator: formatCount(summary.success_rate.numerator),
                        denominator: formatCount(summary.success_rate.denominator),
                      })}
                />
                <MetricCard
                  label={t("dashboard.kpi.failedRuns")}
                  value={formatCount(summary.finished_runs.failed)}
                  href="/runs?status=FAILED"
                  emphasis={summary.finished_runs.failed > 0}
                  emphasisTone="danger"
                />
              </div>
              <div className="kpi-grid">
                <MetricCard
                  label={t("dashboard.kpi.p95Latency")}
                  value={summary.latency.p95_ms === null ? "—" : formatDurationMs(summary.latency.p95_ms)}
                  hint={summary.latency.sample_count > 0
                    ? t("dashboard.kpi.p95Hint", {
                        p50: summary.latency.p50_ms === null ? "—" : formatDurationMs(summary.latency.p50_ms),
                        count: formatCount(summary.latency.sample_count),
                      })
                    : t("dashboard.kpi.noSamples")}
                />
                <MetricCard
                  label={t("dashboard.kpi.tokensPerRun")}
                  value={summary.usage.avg_tokens_per_run === null ? "—" : formatCount(summary.usage.avg_tokens_per_run)}
                  hint={summary.usage.known_usage_count > 0
                    ? t("dashboard.kpi.tokensHint", {
                        known: formatCount(summary.usage.known_usage_count),
                        unknown: formatCount(summary.usage.unknown_usage_count),
                      })
                    : t("dashboard.kpi.noUsage")}
                />
                <MetricCard
                  label={t("dashboard.kpi.costPerSuccess")}
                  value={
                    summary.cost.mixed_currency
                      ? t("dashboard.cost.mixed")
                      : summary.cost.cost_per_successful_run === null
                        ? "—"
                        : formatCurrencyAmount(summary.cost.cost_per_successful_run, null)
                  }
                  unit={
                    summary.cost.mixed_currency || summary.cost.cost_per_successful_run === null
                      ? null
                      : summary.cost.currency
                  }
                  hint={summary.cost.mixed_currency
                    ? t("dashboard.cost.mixedNote")
                    : summary.cost.successful_cost_denominator > 0
                      ? t("dashboard.kpi.costHint", { count: formatCount(summary.cost.successful_cost_denominator) })
                      : t("dashboard.kpi.noCost")}
                />
              </div>
            </section>
            <section className="dashboard-live" aria-labelledby="dashboard-live-title">
              <div className="dashboard-live-heading">
                <h2 id="dashboard-live-title">{t("dashboard.period.live")}</h2>
                {(summary.current.waiting_approval_count > 0 || summary.current.needs_attention_count > 0) &&
                  <span className="dashboard-live-attention">{t("dashboard.period.action")}</span>}
              </div>
              <div className="op-grid">
                <MetricCard label={t("dashboard.ops.running")} value={formatCount(summary.current.running_count)} href="/runs?status=RUNNING" />
                <MetricCard
                  label={t("dashboard.ops.waitingApproval")}
                  value={formatCount(summary.current.waiting_approval_count)}
                  href="/approvals"
                  emphasis={summary.current.waiting_approval_count > 0}
                  emphasisTone="attention"
                />
                <MetricCard
                  label={t("dashboard.ops.cancelRequested")}
                  value={formatCount(summary.current.cancel_requested_count)}
                  href="/runs?status=CANCEL_REQUESTED"
                  emphasis={summary.current.cancel_requested_count > 0}
                  emphasisTone="warning"
                />
                <MetricCard
                  label={t("dashboard.ops.needsAttention")}
                  value={formatCount(summary.current.needs_attention_count)}
                  href="/runs?status=NEEDS_ATTENTION"
                  emphasis={summary.current.needs_attention_count > 0}
                  emphasisTone="attention"
                />
                <MetricCard
                  label={t("dashboard.ops.unknownOutcome")}
                  value={formatCount(summary.current.unknown_outcome_action_count)}
                  hint={summary.current.unknown_outcome_action_count > 0 ? t("dashboard.ops.unknownOutcomeHint") : undefined}
                  href="/runs?status=NEEDS_ATTENTION"
                  emphasis={summary.current.unknown_outcome_action_count > 0}
                  emphasisTone="warning"
                />
              </div>
            </section>
          </div>

          {summary.success_rate.denominator === 0 && summary.current.running_count === 0 && (
            <details className="dashboard-start-guide">
              <summary>{t("dashboard.onboarding.title")}</summary>
              <div className="split-list">
                <Link className="stat-row" href="/settings/models">
                  <span className="stat-row-lead">{t("dashboard.onboarding.step1")}</span>
                  <span className="stat-row-meta stat-row-meta-end">{t("dashboard.onboarding.step1Hint")}</span>
                </Link>
                <Link className="stat-row" href="/agents">
                  <span className="stat-row-lead">{t("dashboard.onboarding.step2")}</span>
                  <span className="stat-row-meta stat-row-meta-end">{t("dashboard.onboarding.step2Hint")}</span>
                </Link>
                <Link className="stat-row" href="/knowledge">
                  <span className="stat-row-lead">{t("dashboard.onboarding.step3")}</span>
                  <span className="stat-row-meta stat-row-meta-end">{t("dashboard.onboarding.step3Hint")}</span>
                </Link>
              </div>
            </details>
          )}
          <div className="operations-diagnostics">
            <Panel
              title={t("dashboard.trend.title")}
              actions={
                <span className="state-hint">
                  {t(
                    "common.utcBucket",
                    {
                      bucket:
                        timeseries?.bucket === "hour"
                          ? t("common.bucketHour")
                          : timeseries?.bucket === "day"
                            ? t("common.bucketDay")
                            : (timeseries?.bucket ?? t("common.bucketDay")),
                    },
                  )}
                </span>
              }
            >
              {!timeseries || timeseries.items.length === 0 ? (
                <EmptyState title={t("dashboard.trend.empty")} />
              ) : (
                <TimeseriesChart data={timeseries} />
              )}
            </Panel>
            <Panel title={t("dashboard.approvals.title")} ariaLabel={t("dashboard.approvals.title")}>
              <div className="run-facts">
                <span>{t("dashboard.approvals.decisionTotal")}<strong>{formatCount(summary.approvals.approval_total)}</strong></span>
                <span>{t("dashboard.approvals.waitP50")}<strong>{summary.approvals.wait_latency.p50_ms === null ? "—" : formatDurationMs(summary.approvals.wait_latency.p50_ms)}</strong></span>
                <span>{t("dashboard.approvals.waitP95")}<strong>{summary.approvals.wait_latency.p95_ms === null ? "—" : formatDurationMs(summary.approvals.wait_latency.p95_ms)}</strong></span>
              </div>
              <div className="dashboard-distribution"><h3>{t("dashboard.approvals.decisions")}</h3>
              <CountChips
                entries={[
                  ["PENDING", summary.approvals.pending, t("run.chips.pending", { count: formatCount(summary.approvals.pending) })],
                  ["APPROVED", summary.approvals.approved, t("run.chips.approved", { count: formatCount(summary.approvals.approved) })],
                  ["DENIED", summary.approvals.denied, t("run.chips.denied", { count: formatCount(summary.approvals.denied) })],
                  ["EXPIRED", summary.approvals.expired, t("dashboard.approvals.expired", { count: formatCount(summary.approvals.expired) })],
                  ["CANCELLED", summary.approvals.cancelled, t("dashboard.approvals.cancelled", { count: formatCount(summary.approvals.cancelled) })],
                ]}
              />
              </div>
              <div className="dashboard-distribution"><h3>{t("dashboard.approvals.executionDistribution")}</h3>
              <CountChips
                entries={[
                  ["NOT_STARTED", summary.approvals.execution_not_started, t("dashboard.approvals.executionNotStarted", { count: formatCount(summary.approvals.execution_not_started) })],
                  ["CLAIMED", summary.approvals.claimed, t("dashboard.approvals.executionClaimed", { count: formatCount(summary.approvals.claimed) })],
                  ["SUCCEEDED", summary.approvals.succeeded, t("dashboard.approvals.executionSucceeded", { count: formatCount(summary.approvals.succeeded) })],
                  ["FAILED", summary.approvals.failed, t("dashboard.approvals.executionFailed", { count: formatCount(summary.approvals.failed) })],
                  ["UNKNOWN_OUTCOME", summary.approvals.unknown_outcome, t("dashboard.approvals.executionUnknown", { count: formatCount(summary.approvals.unknown_outcome) })],
                ]}
              />
              </div>
              <Link className="dashboard-text-action" href="/approvals">{t("nav.approvals")} <span aria-hidden="true">→</span></Link>
            </Panel>
          </div>

          <div className="dashboard-columns">
            <Panel title={t("dashboard.failures.title")}>
              {!failures || failures.categories.length === 0 ? (
                <EmptyState title={t("dashboard.failures.empty")} hint={t("dashboard.failures.emptyHint")} />
              ) : (
                <div className="failure-bars">
                  {failures.categories.map((item) => (
                    <button
                      className="bar-row"
                      type="button"
                      key={item.failure_category}
                      aria-pressed={selectedCategory === item.failure_category}
                      onClick={() =>
                        void loadFailures(selectedCategory === item.failure_category ? null : item.failure_category)
                      }
                    >
                      <span className="bar-row-name">{failureCategoryLabel(item.failure_category)}</span>
                      <span className="bar-track">
                        <span
                          className="bar-fill"
                          style={{
                            width: `${item.percentage === null ? 0 : Math.max(item.percentage * 100, 1)}%`,
                            background: failureCategoryTone(item.failure_category),
                          }}
                        />
                      </span>
                      <span className="bar-row-value">
                        {formatNumber(item.count)} · {item.percentage === null ? "—" : formatPercent(item.percentage)}
                      </span>
                    </button>
                  ))}
                </div>
              )}
              {(() => {
                const totals = new Map<string, number>();
                for (const category of failures?.categories ?? []) {
                  for (const entry of category.top_failure_codes) {
                    totals.set(entry.failure_code, (totals.get(entry.failure_code) ?? 0) + entry.count);
                  }
                }
                const top = [...totals.entries()].sort((a, b) => b[1] - a[1]).slice(0, 8);
                if (top.length === 0) return null;
                const groups = new Map<string, { count: number; codes: Array<{ failure_code: string; count: number }> }>();
                for (const [code, count] of top) {
                  const label = errorText(code, t("dashboard.failureCodes.unknown"));
                  const group = groups.get(label) ?? { count: 0, codes: [] };
                  group.count += count;
                  group.codes.push({ failure_code: code, count });
                  groups.set(label, group);
                }
                return (
                  <div className="failure-codes">
                    <p className="state-title">{t("dashboard.failureCodes.title")}</p>
                    <ul className="failure-code-list">
                      {[...groups].sort(([, a], [, b]) => b.count - a.count).map(([label, group]) => (
                        <li key={label}>
                          <div style={{ minWidth: 0 }}>
                            <strong>{label}</strong>
                            <TechnicalDetails value={group.codes} />
                          </div>
                          <span>{formatCount(group.count)}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                );
              })()}
            </Panel>

            <Panel title={t("dashboard.cost.title")}>
              {summary.cost.mixed_currency && <p className="state-hint">{t("dashboard.cost.mixedNote")}</p>}
              {summary.cost.currencies.length === 0 ? (
                <EmptyState title={t("dashboard.cost.empty")} hint={t("dashboard.cost.emptyHint")} />
              ) : (
                <div className="split-list">
                  {summary.cost.currencies.map((item) => (
                    <div className="stat-row" key={item.currency}>
                      <span className="stat-row-lead">{item.currency}</span>
                      <span className="stat-row-value" title={item.total_cost === null ? undefined : String(item.total_cost)}>
                        {item.total_cost === null ? t("common.unknown") : formatCurrencyAmount(item.total_cost, null)}
                      </span>
                      <span className="stat-row-meta">
                        {t("dashboard.cost.samples", {
                          estimated: formatCount(item.estimated_count),
                          exact: formatCount(item.exact_count),
                        })}
                      </span>
                      <span className="stat-row-meta stat-row-meta-end">
                        {t("dashboard.cost.perSuccess", {
                          value:
                            item.cost_per_successful_run === null
                              ? t("common.unknown")
                              : formatCurrencyAmount(item.cost_per_successful_run, null),
                        })}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </Panel>
          </div>

          <div className="dashboard-columns dashboard-record-panels">
            <Panel
              title={t("dashboard.versions.title")}
              actions={<span className="state-hint">{t("dashboard.versions.noRanking")}</span>}
            >
              {!versions || versions.items.length === 0 ? (
                <EmptyState title={t("dashboard.versions.empty")} />
              ) : (
                <div className="data-table dashboard-versions-wrap" tabIndex={0} role="region"
                  aria-label={t("dashboard.versions.title")}>
                  <table className="dashboard-versions-table">
                    <thead>
                      <tr>
                        <th scope="col">{t("dashboard.versions.version")}</th>
                        <th scope="col">{t("nav.runs")}</th>
                        <th scope="col">{t("dashboard.versions.result")}</th>
                        <th scope="col">{t("dashboard.kpi.p95Latency")}</th>
                        <th scope="col">{t("dashboard.trend.cost")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {versions.items.map((item) => (
                        <tr key={item.agent_version_id}>
                          <th scope="row">
                            <Link href={`/runs?agent_version_id=${encodeURIComponent(item.agent_version_id)}`}>
                              <strong>v{item.version_number}</strong>
                            </Link>
                            <TechnicalDetails value={{ agent_version_id: item.agent_version_id }} />
                          </th>
                          <td>
                            <strong>{formatCount(item.run_count)}</strong>
                            {item.avg_tokens !== null && <small>
                              {t("dashboard.versions.avgTokens", { count: formatCount(item.avg_tokens) })}
                            </small>}
                          </td>
                          <td>
                            <div className="dashboard-version-status">
                              {([
                                ["SUCCEEDED", item.success_count],
                                ["FAILED", item.failed_count],
                                ["NEEDS_ATTENTION", item.needs_attention_count],
                              ] as const).filter(([, count]) => count > 0).map(([status, count]) => (
                                <StatusBadge key={status} status={status} label={`${statusLabel(status)} ${formatCount(count)}`} />
                              ))}
                            </div>
                          </td>
                          <td>{item.p95_latency_ms === null ? "—" : formatDurationMs(item.p95_latency_ms)}</td>
                          <td>{item.cost_by_currency.length === 0 ? "—" : item.cost_by_currency.map(({ currency, total_cost }) => (
                            <span className="dashboard-version-cost" key={currency}>
                              {total_cost === null ? "—" : formatCurrencyAmount(total_cost, currency)}
                            </span>
                          ))}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Panel>

            <Panel
              title={t("dashboard.failureRuns.title")}
              actions={
                <span className="state-hint">
                  {selectedCategory
                    ? failureCategoryLabel(selectedCategory)
                    : t("dashboard.failureRuns.allCategories")}
                </span>
              }
            >
              {!failures || failures.items.length === 0 ? (
                <EmptyState title={t("dashboard.failureRuns.empty")} hint={t("dashboard.failureRuns.emptyHint")} />
              ) : (
                <div className="split-list">
                  {failures.items.map((item) => {
                    const category = failureCategoryLabel(item.failure_category);
                    const explanation = errorText(item.failure_code, t("dashboard.failureCodes.unknown"));
                    const actionExplanation = item.action_failure_code ? errorText(item.action_failure_code, "") : "";
                    return (
                      <article className="dashboard-failure-record" key={item.run_id}>
                        <Link className="dashboard-error-detail" href={`/runs/${encodeURIComponent(item.run_id)}`}
                          aria-label={`${explanation}, ${category}, v${item.agent_version_number}, ${formatDateTime(item.started_at)}`}>
                          <strong>{explanation}</strong>
                        </Link>
                        <span className="dashboard-failure-meta" style={{ flexWrap: "wrap" }}>
                          <StatusBadge status={item.status} />
                          <span>{category} · v{item.agent_version_number}</span>
                          <time dateTime={item.started_at}>{formatDateTime(item.started_at)}</time>
                        </span>
                        {actionExplanation && actionExplanation !== explanation && (
                          <span className="stat-row-meta">{actionExplanation}</span>
                        )}
                        <div style={{ gridColumn: "1 / -1", minWidth: 0 }}>
                          <TechnicalDetails value={{
                            run_id: item.run_id,
                            failure_code: item.failure_code,
                            action_failure_code: item.action_failure_code ?? undefined,
                          }} />
                        </div>
                      </article>
                    );
                  })}
                  <div className="stat-row">
                    <Link className="button button-ghost" href="/runs?status=FAILED">
                      {t("dashboard.failureRuns.viewAll")}
                    </Link>
                  </div>
                </div>
              )}
            </Panel>
          </div>
        </>
      )}
    </div>
  );
}

type TrendPoint = TimeseriesResponse["items"][number];

const RUN_SEGMENTS = [
  ["succeeded", "success", "dashboard.trend.legendSucceeded"],
  ["failed", "danger", "dashboard.trend.legendFailed"],
  ["needs_attention", "attention", "dashboard.trend.legendNeedsAttention"],
  ["other", "neutral", "dashboard.trend.legendOther"],
] as const;

function chartBuckets(data: TimeseriesResponse): TrendPoint[] {
  const step = (data.bucket === "hour" ? 1 : 24) * 60 * 60 * 1000;
  const start = Math.floor(Date.parse(data.window.from) / step) * step;
  const end = Date.parse(data.window.to);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start || (end - start) / step > 96) return data.items;
  const recorded = new Map(data.items.map((point) => [Date.parse(point.bucket), point]));
  return Array.from({ length: Math.ceil((end - start) / step) }, (_, index) => {
    const time = start + index * step;
    return recorded.get(time) ?? {
      bucket: new Date(time).toISOString(),
      runs: 0,
      succeeded: 0,
      failed: 0,
      needs_attention: 0,
      tokens: null,
      cost_by_currency: [],
    };
  });
}

function otherRunCount(point: TrendPoint): number {
  return Math.max(0, point.runs - point.succeeded - point.failed - point.needs_attention);
}

function TimeseriesChart({ data }: { data: TimeseriesResponse }) {
  const { t, locale, formatCount, formatCurrencyAmount } = useI18n();
  const [bucket, setBucket] = useState<string>();
  const [view, setView] = useState<"runs" | "cost">("runs");
  const plot = useRef<HTMLDivElement>(null);
  const points = chartBuckets(data);
  const currencySet = new Set(data.items.flatMap((point) => point.cost_by_currency.map(({ currency }) => currency)));
  const currency = currencySet.size === 1 ? [...currencySet][0] : null;
  const costs = points.map(({ cost_by_currency }) => {
    const amount = cost_by_currency[0]?.total_cost;
    return amount == null || !Number.isFinite(Number(amount)) ? null : Number(amount);
  });
  const showCost = view === "cost" && currency !== null;
  const chosen = points.findIndex((point) => point.bucket === bucket);
  const latest = points.findIndex((point) => Date.parse(point.bucket) === Date.parse(data.items.at(-1)?.bucket ?? ""));
  const activeIndex = chosen >= 0 ? chosen : latest >= 0 ? latest : points.length - 1;
  const active = points[activeIndex];
  const plotMax = showCost
    ? Math.max(...costs.map((cost) => cost ?? 0), Number.EPSILON)
    : Math.max(...points.map((point) => point.runs), 1);
  const dateFormat = new Intl.DateTimeFormat(locale, {
    month: "short", day: "numeric", timeZone: "UTC",
    ...(data.bucket === "hour" ? { hour: "2-digit", minute: "2-digit" } : {}),
  });

  useEffect(() => {
    const scroll = plot.current?.parentElement;
    const bar = plot.current?.children[activeIndex] as HTMLElement | undefined;
    if (!scroll || !bar) return;
    if (bar.offsetLeft < scroll.scrollLeft) scroll.scrollLeft = bar.offsetLeft;
    if (bar.offsetLeft + bar.offsetWidth > scroll.scrollLeft + scroll.clientWidth) {
      scroll.scrollLeft = bar.offsetLeft + bar.offsetWidth - scroll.clientWidth;
    }
  }, [activeIndex, data.window.from]);

  function moveBucket(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const key = event.key;
    if (key !== "ArrowRight" && key !== "ArrowLeft" && key !== "Home" && key !== "End") return;
    event.preventDefault();
    const next = key === "Home" ? 0 : key === "End" ? points.length - 1
      : Math.max(0, Math.min(points.length - 1, index + (key === "ArrowRight" ? 1 : -1)));
    setBucket(points[next].bucket);
    plot.current?.querySelectorAll("button")[next]?.focus();
  }

  return (
    <div className="dashboard-trend">
      <div className="dashboard-trend-toolbar">
        {currency && (
          <div className="tab-strip dashboard-trend-switch" role="group" aria-label={t("dashboard.trend.view")}>
            <button type="button" aria-pressed={!showCost} onClick={() => setView("runs")}>{t("nav.runs")}</button>
            <button type="button" aria-pressed={showCost} onClick={() => setView("cost")}>{t("dashboard.trend.cost")}</button>
          </div>
        )}
        {!showCost && <div className="dashboard-trend-legend">
          {RUN_SEGMENTS.map(([key, tone, label]) => (
            <span key={key} data-tone={tone}><i aria-hidden="true" />{t(label)}</span>
          ))}
        </div>}
        {showCost && <span className="state-hint">{t("dashboard.trend.costLine", { currency })}</span>}
      </div>
      <div className="dashboard-plot-frame">
        <div className="dashboard-plot-scale" aria-hidden="true">
          <span>{showCost ? formatCurrencyAmount(plotMax, null) : formatCount(plotMax)}</span>
          <span>0</span>
        </div>
        <div className="dashboard-plot-scroll" style={{ "--bucket-count": points.length } as CSSProperties}>
          <div className="dashboard-plot" ref={plot} role="group" aria-label={t("dashboard.trend.buckets")}>
            {points.map((point, index) => {
              const activeBar = index === activeIndex;
              const relative = ((showCost ? costs[index] ?? 0 : point.runs) / plotMax) * 100;
              const label = dateFormat.format(new Date(point.bucket));
              return (
                <button key={point.bucket} type="button" aria-pressed={activeBar} tabIndex={activeBar ? 0 : -1}
                  aria-label={`${label} · ${showCost ? costs[index] === null ? t("common.unknown") : formatCurrencyAmount(costs[index], currency) : formatCount(point.runs)}`}
                  onClick={() => setBucket(point.bucket)} onKeyDown={(event) => moveBucket(event, index)}>
                  <span className="dashboard-plot-column" aria-hidden="true" style={{ "--bar-height": `${relative}%` } as CSSProperties}
                    data-empty={relative === 0 || undefined} data-missing={showCost && costs[index] === null || undefined}>
                    {showCost ? <i data-tone="accent" /> : RUN_SEGMENTS.map(([key, tone]) => {
                      const amount = key === "other" ? otherRunCount(point) : point[key];
                      return amount > 0 ? <i key={key} data-tone={tone} style={{ flexGrow: amount }} /> : null;
                    })}
                  </span>
                </button>
              );
            })}
          </div>
          <div className="dashboard-plot-dates" aria-hidden="true">
            <time dateTime={points[0].bucket}>{dateFormat.format(new Date(points[0].bucket))}</time>
            {points.length > 1 && <time dateTime={points.at(-1)?.bucket}>{dateFormat.format(new Date(points.at(-1)!.bucket))}</time>}
          </div>
        </div>
      </div>
      <section className="dashboard-point" aria-label={t("dashboard.trend.selected")}>
        <time dateTime={active.bucket}>{dateFormat.format(new Date(active.bucket))}</time>
        <dl>
          <div><dt>{t("nav.runs")}</dt><dd>{formatCount(active.runs)}</dd></div>
          {RUN_SEGMENTS.map(([key, tone, label]) => {
            const count = key === "other" ? otherRunCount(active) : active[key];
            if (count === 0 && key === "other") return null;
            return <div key={key} data-tone={tone}><dt>{t(label)}</dt><dd>{formatCount(count)}</dd></div>;
          })}
          <div><dt>Tokens</dt><dd>{active.tokens === null ? "—" : formatCount(active.tokens)}</dd></div>
          <div><dt>{t("dashboard.trend.cost")}</dt>
            <dd>{active.cost_by_currency.length > 0 ? active.cost_by_currency.map(({ currency: code, total_cost }) => (
              <span key={code}>{total_cost === null ? "—" : formatCurrencyAmount(total_cost, code)}</span>
            )) : "—"}</dd></div>
        </dl>
      </section>
    </div>
  );
}
