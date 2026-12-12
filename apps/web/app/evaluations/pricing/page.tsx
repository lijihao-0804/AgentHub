"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { CatalogPageHeader } from "@/components/catalog/catalog-layout";
import HashValue from "@/components/evaluation/hash-value";
import { EmptyState, ErrorState, InlineError, LoadingState, Panel, SessionRequired } from "@/components/ui/states";
import { ApiError, toApiError } from "@/lib/api/client";
import { PricingSnapshot, createPricingSnapshot, listPricingSnapshots } from "@/lib/api/evaluation";
import { useFrontendSession } from "@/components/providers/session-provider";
import { useI18n } from "@/i18n/provider";

function nowLocalIso(): string {
  const now = new Date();
  now.setSeconds(0, 0);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}T${pad(now.getHours())}:${pad(now.getMinutes())}`;
}

function initialPricingForm() {
  return {
    name: "",
    provider: "",
    model: "",
    currency: "USD",
    inputPrice: "",
    outputPrice: "",
    cachedPrice: "",
    effectiveAt: nowLocalIso(),
    sourceNote: "",
  };
}

type PricingValidationKey =
  | "evaluation.pricing.validation.required"
  | "evaluation.pricing.validation.currency"
  | "evaluation.pricing.validation.price"
  | "evaluation.pricing.validation.effectiveAt"
  | "evaluation.pricing.validation.length";

function validatePricingForm(form: ReturnType<typeof initialPricingForm>): PricingValidationKey | null {
  if (
    !form.name.trim() ||
    !form.provider.trim() ||
    !form.model.trim() ||
    !form.inputPrice.trim() ||
    !form.outputPrice.trim() ||
    !form.effectiveAt.trim() ||
    !form.sourceNote.trim()
  ) {
    return "evaluation.pricing.validation.required";
  }
  if (
    form.name.trim().length > 200 ||
    form.provider.trim().length > 100 ||
    form.model.trim().length > 200 ||
    form.sourceNote.trim().length > 4_000
  ) {
    return "evaluation.pricing.validation.length";
  }
  if (!/^[a-z]{3}$/i.test(form.currency.trim())) {
    return "evaluation.pricing.validation.currency";
  }
  const validPrice = (value: string) => /^(?:\d{1,12}(?:\.\d{0,8})?|\.\d{1,8})$/.test(value.trim());
  if (
    !validPrice(form.inputPrice) ||
    !validPrice(form.outputPrice) ||
    (form.cachedPrice.trim() !== "" && !validPrice(form.cachedPrice))
  ) {
    return "evaluation.pricing.validation.price";
  }
  if (!Number.isFinite(Date.parse(form.effectiveAt))) {
    return "evaluation.pricing.validation.effectiveAt";
  }
  return null;
}

export default function EvaluationPricingPage() {
  const { t, locale, formatDateTime } = useI18n();
  const cancelLabel = locale === "zh-CN" ? "取消" : "Cancel";
  const { workspaceId, accessToken, connected, sessionId, permissions } =
    useFrontendSession();
  const canManage = permissions?.includes("evaluation_manage") === true;
  const [snapshots, setSnapshots] = useState<PricingSnapshot[]>([]);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState(initialPricingForm);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<ApiError | null>(null);
  const [validationError, setValidationError] = useState<PricingValidationKey | null>(null);
  const [createdNotice, setCreatedNotice] = useState(false);
  const activeSessionRef = useRef(sessionId);
  activeSessionRef.current = sessionId;

  useEffect(() => {
    setSnapshots([]);
    setError(null);
    setLoading(false);
    setLoaded(false);
    setShowForm(false);
    setForm(initialPricingForm());
    setCreating(false);
    setCreateError(null);
    setValidationError(null);
    setCreatedNotice(false);
  }, [sessionId]);

  const input = { workspaceId, accessToken };

  const refresh = useCallback(async () => {
    setError(null);
    if (!connected) return;
    const requestSessionId = sessionId;
    setLoading(true);
    try {
      const nextSnapshots = await listPricingSnapshots(input);
      if (activeSessionRef.current !== requestSessionId) return;
      setSnapshots(nextSnapshots);
      setLoaded(true);
    } catch (caught) {
      if (activeSessionRef.current === requestSessionId) setError(toApiError(caught, ""));
    } finally {
      if (activeSessionRef.current === requestSessionId) setLoading(false);
    }
  }, [connected, workspaceId, accessToken, sessionId]);

  useEffect(() => {
    if (connected && !loaded) void refresh();
  }, [connected, loaded, refresh]);

  function update<K extends keyof typeof form>(key: K, value: string) {
    setForm((current) => ({ ...current, [key]: value }));
    setValidationError(null);
  }

  /** Prices are submitted as strings so the backend Decimal parses them exactly. */
  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canManage) return;
    setCreateError(null);
    const validation = validatePricingForm(form);
    if (validation) {
      setValidationError(validation);
      return;
    }
    setValidationError(null);
    const requestSessionId = sessionId;
    setCreating(true);
    try {
      await createPricingSnapshot(input, {
        name: form.name.trim(),
        provider: form.provider.trim(),
        model: form.model.trim(),
        currency: form.currency.trim().toUpperCase().slice(0, 3),
        input_price_per_1m: form.inputPrice.trim(),
        output_price_per_1m: form.outputPrice.trim(),
        cached_input_price_per_1m: form.cachedPrice.trim() || null,
        effective_at: new Date(form.effectiveAt).toISOString(),
        source_note: form.sourceNote.trim(),
      });
      if (activeSessionRef.current !== requestSessionId) return;
      setForm((current) => ({ ...current, name: "", provider: "", model: "", inputPrice: "", outputPrice: "", cachedPrice: "", sourceNote: "" }));
      setValidationError(null);
      setShowForm(false);
      setCreatedNotice(true);
      await refresh();
    } catch (caught) {
      const apiError = toApiError(caught, "");
      if (activeSessionRef.current === requestSessionId) setCreateError(apiError);
    } finally {
      if (activeSessionRef.current === requestSessionId) setCreating(false);
    }
  }

  if (!connected) {
    return (
      <div className="page operations-page evaluation-data-page">
        <header className="page-header">
          <h1>{t("evaluation.pricing.title")}</h1>
        </header>
        <SessionRequired contextKey="session.context.evaluations" />
      </div>
    );
  }

  return (
    <div className="page operations-page evaluation-data-page">
      <CatalogPageHeader
        title={t("evaluation.pricing.title")}
        actions={
          canManage ? (
            <button
              type="button"
              className={showForm ? "button button-ghost" : "button button-primary"}
              onClick={() => setShowForm((v) => !v)}
            >
              {showForm ? cancelLabel : t("evaluation.pricing.create")}
            </button>
          ) : undefined
        }
      />

      <Panel ariaLabel={t("evaluation.pricing.title")}>
        {createdNotice && <p className="inline-notice">{t("evaluation.pricing.createdNotice")}</p>}

        {canManage && showForm && (
          <form className="eval-form" onSubmit={submitCreate} noValidate>
            <div className="form-grid">
              <label>
                {t("evaluation.pricing.labels.name")}
                <input required value={form.name} onChange={(e) => update("name", e.target.value)} spellCheck={false} />
              </label>
              <label>
                {t("evaluation.pricing.labels.provider")}
                <input required value={form.provider} onChange={(e) => update("provider", e.target.value)} spellCheck={false} />
              </label>
              <label>
                {t("evaluation.pricing.labels.model")}
                <input required value={form.model} onChange={(e) => update("model", e.target.value)} spellCheck={false} />
              </label>
              <label>
                {t("evaluation.pricing.labels.currency")}
                <input
                  required
                  minLength={3}
                  maxLength={3}
                  value={form.currency}
                  onChange={(e) => update("currency", e.target.value)}
                  spellCheck={false}
                />
              </label>
              <label>
                {t("evaluation.pricing.labels.inputPrice")}
                <input
                  required
                  inputMode="decimal"
                  value={form.inputPrice}
                  onChange={(e) => update("inputPrice", e.target.value)}
                  placeholder={t("evaluation.pricing.pricePlaceholder")}
                  spellCheck={false}
                />
              </label>
              <label>
                {t("evaluation.pricing.labels.outputPrice")}
                <input
                  required
                  inputMode="decimal"
                  value={form.outputPrice}
                  onChange={(e) => update("outputPrice", e.target.value)}
                  placeholder={t("evaluation.pricing.pricePlaceholder")}
                  spellCheck={false}
                />
              </label>
              <label>
                {t("evaluation.pricing.labels.cachedPrice")}
                <input
                  inputMode="decimal"
                  value={form.cachedPrice}
                  onChange={(e) => update("cachedPrice", e.target.value)}
                  placeholder={t("evaluation.pricing.pricePlaceholder")}
                  spellCheck={false}
                />
              </label>
              <label>
                {t("evaluation.pricing.labels.effectiveAt")}
                <input
                  required
                  type="datetime-local"
                  value={form.effectiveAt}
                  onChange={(e) => update("effectiveAt", e.target.value)}
                />
              </label>
              <label>
                {t("evaluation.pricing.labels.sourceNote")}
                <textarea
                  required
                  rows={2}
                  value={form.sourceNote}
                  onChange={(e) => update("sourceNote", e.target.value)}
                />
              </label>
            </div>
            {validationError && <p className="inline-error" role="alert">{t(validationError)}</p>}
            <InlineError error={createError} fallback={t("errors.requestFailed")} />
            <div className="form-actions">
              <button type="submit" className="button button-primary" disabled={creating}>
                {creating ? t("evaluation.pricing.creating") : t("evaluation.pricing.create")}
              </button>
            </div>
          </form>
        )}

        {error && (
          <ErrorState code={error.code} message={error.message || t("errors.loadEvaluation")} onRetry={() => void refresh()} />
        )}
        {loading && snapshots.length === 0 && !error && <LoadingState />}
        {loaded && snapshots.length === 0 && !error && (
          <EmptyState title={t("evaluation.pricing.empty")} hint={t("evaluation.pricing.emptyHint")} />
        )}

        {snapshots.length > 0 && (
          <div className="data-table">
            <table>
              <thead>
                <tr>
                  <th scope="col">{t("evaluation.pricing.columns.name")}</th>
                  <th scope="col" className="tight-cell">{t("evaluation.pricing.columns.provider")}</th>
                  <th scope="col" className="tight-cell">{t("evaluation.pricing.columns.model")}</th>
                  <th scope="col" className="tight-cell">{t("evaluation.pricing.columns.currency")}</th>
                  <th scope="col" className="numeric-cell">{t("evaluation.pricing.columns.input")}</th>
                  <th scope="col" className="numeric-cell">{t("evaluation.pricing.columns.output")}</th>
                  <th scope="col" className="numeric-cell">{t("evaluation.pricing.columns.cached")}</th>
                  <th scope="col" className="tight-cell">{t("evaluation.pricing.columns.effectiveAt")}</th>
                  <th scope="col">{t("evaluation.pricing.columns.hash")}</th>
                </tr>
              </thead>
              <tbody>
                {snapshots.map((snapshot) => (
                  <tr key={snapshot.id}>
                    <td data-label={t("evaluation.pricing.columns.name")} className="tight-cell" title={snapshot.source_note ?? undefined}>{snapshot.name}</td>
                    <td data-label={t("evaluation.pricing.columns.provider")} className="tight-cell">{snapshot.provider}</td>
                    <td data-label={t("evaluation.pricing.columns.model")} className="tight-cell"><code>{snapshot.model}</code></td>
                    <td data-label={t("evaluation.pricing.columns.currency")} className="tight-cell">{snapshot.currency}</td>
                    <td data-label={t("evaluation.pricing.columns.input")} className="numeric-cell">{snapshot.input_price_per_1m}</td>
                    <td data-label={t("evaluation.pricing.columns.output")} className="numeric-cell">{snapshot.output_price_per_1m}</td>
                    <td data-label={t("evaluation.pricing.columns.cached")} className="numeric-cell">
                      {snapshot.cached_input_price_per_1m ?? "—"}
                    </td>
                    <td data-label={t("evaluation.pricing.columns.effectiveAt")} className="tight-cell">{formatDateTime(snapshot.effective_at)}</td>
                    <td data-label={t("evaluation.pricing.columns.hash")} className="tight-cell">
                      <HashValue value={snapshot.content_hash} label={t("evaluation.pricing.columns.hash")} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </div>
  );
}
