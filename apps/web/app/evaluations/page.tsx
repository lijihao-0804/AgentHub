"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";

import IntentPlanner from "@/components/evaluation/intent-planner";
import MetricCard from "@/components/ui/metric-card";
import { ErrorState, LoadingState, SessionRequired } from "@/components/ui/states";
import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import { ApiError, toApiError } from "@/lib/api/client";
import {
  PricingSnapshot,
  ReleaseGatePolicy,
  listDatasets,
  listExperiments,
  listPricingSnapshots,
  listReleaseGatePolicies,
} from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";

export default function EvaluationOverviewPage() {
  const { t, locale, formatNumber } = useI18n();
  const { workspaceId, accessToken, connected, sessionId } = useFrontendSession();
  const [datasetTotal, setDatasetTotal] = useState<number | null>(null);
  const [experimentTotal, setExperimentTotal] = useState<number | null>(null);
  const [pricing, setPricing] = useState<PricingSnapshot[] | null>(null);
  const [policies, setPolicies] = useState<ReleaseGatePolicy[] | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;
  const copy = locale === "zh-CN"
    ? {
        workflow: "评测工作",
        settings: "评测配置",
        openPlatform: "策略与档案",
      }
    : {
        workflow: "Evaluation work",
        settings: "Evaluation settings",
        openPlatform: "Policies & profiles",
      };

  useEffect(() => {
    setDatasetTotal(null);
    setExperimentTotal(null);
    setPricing(null);
    setPolicies(null);
    setError(null);
    setLoading(false);
    setLoaded(false);
  }, [sessionId]);

  useEffect(() => {
    if (!connected || loaded) return;
    const requestSessionId = sessionId;
    setLoaded(true);
    setLoading(true);
    setError(null);
    const input = { workspaceId, accessToken };
    Promise.all([
      // The overview needs totals and skips fetching full dataset and experiment lists.
      listDatasets(input, { limit: 1 }),
      listExperiments(input, { limit: 1 }),
      listPricingSnapshots(input),
      listReleaseGatePolicies(input),
    ])
      .then(([d, e, p, g]) => {
        if (activeSessionRef.current !== requestSessionId) return;
        setDatasetTotal(d.total);
        setExperimentTotal(e.total);
        setPricing(p);
        setPolicies(g);
      })
      .catch((caught) => {
        if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
      })
      .finally(() => {
        if (activeSessionRef.current === requestSessionId) setLoading(false);
      });
  }, [connected, loaded, workspaceId, accessToken, sessionId]);

  if (!connected) {
    return (
      <div className="page operations-page operations-evaluations">
        <header className="page-header">
          <h1>{t("evaluation.overview.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  return (
    <div className="page operations-page operations-evaluations">
      <CatalogPageHeader
        title={t("evaluation.overview.title")}
        actions={
          <>
            <Link className="button button-ghost" href="/evaluations/gateway-comparison">{t("evaluation.gatewayComparison")}</Link>
            <Link className="button button-ghost" href="/evaluations/voice">{t("evaluation.voice.title")}</Link>
            <Link className="button button-ghost" href="/evaluations/platform">{copy.openPlatform}</Link>
          </>
        }
      />

      <IntentPlanner />
      {error && (
        <ErrorState
          code={error.code}
          message={error.message || t("errors.loadEvaluation")}
          onRetry={() => setLoaded(false)}
        />
      )}
      {(loading || datasetTotal === null) && !error && <LoadingState />}

      {!loading && !error && datasetTotal !== null && experimentTotal !== null && pricing && policies && (
        <div className="evaluation-overview">
          <section className="evaluation-overview-group evaluation-summary" aria-labelledby="evaluation-work">
            <h2 id="evaluation-work">{copy.workflow}</h2>
            <div className="evaluation-overview-metrics">
              <MetricCard
                label={t("evaluation.overview.datasets")}
                value={formatNumber(datasetTotal)}
                href="/evaluations/datasets"
              />
              <MetricCard
                label={t("evaluation.overview.experiments")}
                value={formatNumber(experimentTotal)}
                href="/evaluations/experiments"
              />
            </div>
          </section>
          <section className="evaluation-overview-group" aria-labelledby="evaluation-settings">
            <h2 id="evaluation-settings">{copy.settings}</h2>
            <div className="evaluation-overview-metrics">
              <MetricCard
                label={t("evaluation.overview.pricing")}
                value={formatNumber(pricing.length)}
                href="/evaluations/pricing"
              />
              <MetricCard
                label={t("evaluation.overview.policies")}
                value={formatNumber(policies.length)}
                href="/evaluations/release-gates"
              />
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
