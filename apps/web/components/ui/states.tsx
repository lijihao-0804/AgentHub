"use client";

import { canCreateWorkspaceIn } from "@/lib/api/tenancy";
import Link from "next/link";
import type { ReactNode } from "react";

import { useI18n } from "@/i18n/provider";
import type { MessageKey } from "@/i18n/messages";
import type { ApiError } from "@/lib/api/client";
import { useFrontendSession } from "@/components/providers/session-provider";
import TechnicalDetails from "@/components/ui/technical-details";

/** Quiet, structural placeholder for "nothing here yet". */
export function EmptyState({
  title,
  hint,
  actions,
}: {
  title: string;
  hint?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="state-block state-empty">
      <p className="state-title">{title}</p>
      {hint && <p className="state-hint">{hint}</p>}
      {actions && <div className="form-actions">{actions}</div>}
    </div>
  );
}

function readableError(message: string | undefined, fallback: string): string {
  const text = message?.trim();
  return text && !/^[\[{]|\S{32,}|\b[A-Z0-9]+(?:_[A-Z0-9]+){2,}\b/.test(text) ? text : fallback;
}

/** Reader-facing error with the API code available on demand. */
export function ErrorState({
  code,
  message,
  hint,
  onRetry,
}: {
  code: string;
  message: string;
  hint?: string;
  onRetry?: () => void;
}) {
  const { t, errorText } = useI18n();
  return (
    <div className="state-block state-error" role="alert">
      <p className="state-title">{errorText(code, readableError(message, t("errors.requestFailed")))}</p>
      {hint && <p className="state-hint">{hint}</p>}
      {code && <TechnicalDetails value={{ code }} />}
      {onRetry && (
        <button type="button" className="button button-ghost" onClick={onRetry}>
          {t("common.retry")}
        </button>
      )}
    </div>
  );
}

/**
 * One-line error for forms and panels, where a full block would push the
 * control the reader is trying to fix off the screen.
 */
export function InlineError({
  error,
  fallback,
}: {
  error: ApiError | null | undefined;
  fallback?: string;
}) {
  const { t, errorText } = useI18n();
  if (!error) return null;
  return (
    <div className="inline-error" role="alert">
      <p>{errorText(error.code, readableError(error.message, fallback || t("errors.requestFailed")))}</p>
      {error.code && <TechnicalDetails value={{ code: error.code }} />}
    </div>
  );
}

/** Structured section-level loading placeholder (no full-page blocking). */
export function LoadingState({ label }: { label?: string }) {
  const { t } = useI18n();
  return (
    <div className="state-block state-loading" role="status" aria-live="polite">
      <span className="loading-bar" aria-hidden="true" />
      <span>{label ?? t("common.loading")}</span>
    </div>
  );
}

/**
 * Rendered by workspace-scoped pages when the signed-in user has no
 * active workspace selected. Opening the selector loads the page in
 * place; if the account has no workspace yet, onboarding is offered.
 */
export function SessionRequired({ contextKey }: { contextKey?: MessageKey }) {
  const { t } = useI18n();
  const { openPanel, workspaces, organizations, tenancyLoading, tenancyError, reloadTenancy } =
    useFrontendSession();
  const context = contextKey ? t(contextKey) : undefined;

  if (tenancyLoading) return <LoadingState />;
  if (tenancyError) {
    return (
      <ErrorState
        code={tenancyError.code}
        message={tenancyError.message || t("errors.loadWorkspaces")}
        onRetry={reloadTenancy}
      />
    );
  }

  if (workspaces.length === 0) {
    const hasManageableOrganization = organizations.some(canCreateWorkspaceIn);
    return (
      <div className="state-block state-session">
        <p className="state-title">{t("workspace.noWorkspaces")}</p>
        <Link className="button button-primary" href={
          hasManageableOrganization ? "/settings#create-workspace" : "/settings#create-organization"
        }>
          {t(hasManageableOrganization ? "workspace.createWorkspace" : "settings.createOrganization")}
        </Link>
      </div>
    );
  }

  return (
    <div className="state-block state-session">
      <p className="state-title">{t("session.requiredTitle")}</p>
      <p className="state-hint">{t("session.requiredHint", { context: context ?? "" })}</p>
      <button type="button" className="button button-primary" onClick={openPanel}>
        {t("session.configure")}
      </button>
    </div>
  );
}

export function Panel({
  title,
  eyebrow,
  actions,
  children,
  ariaLabel,
}: {
  title?: string;
  eyebrow?: string;
  actions?: ReactNode;
  children?: ReactNode;
  ariaLabel?: string;
}) {
  const hasHeading = Boolean(title || eyebrow);
  const label = ariaLabel ?? title;
  return (
    <section className="panel" aria-label={label}>
      {(hasHeading || actions) && (
        <div className="panel-heading">
          {hasHeading && (
            <div>
              {eyebrow && <p className="eyebrow">{eyebrow}</p>}
              {title && <h2>{title}</h2>}
            </div>
          )}
          {actions && <div className="panel-actions">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  );
}
