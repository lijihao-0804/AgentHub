"use client";

import { useEffect, useId, useRef, useState } from "react";

import { useI18n } from "@/i18n/provider";

type CopyStatus = "idle" | "copied" | "failed";

export async function writeTechnicalValue(value: string): Promise<boolean> {
  if (
    typeof navigator === "undefined"
    || !navigator.clipboard
    || typeof navigator.clipboard.writeText !== "function"
  ) {
    return false;
  }
  try {
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    return false;
  }
}

export function TechnicalCopyButton({
  value,
  label,
}: {
  value: string;
  label?: string;
}) {
  const { t } = useI18n();
  const [status, setStatus] = useState<CopyStatus>("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  function resetAfter(delay: number) {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setStatus("idle"), delay);
  }

  async function copy() {
    const copied = await writeTechnicalValue(value);
    if (copied) {
      setStatus("copied");
      resetAfter(1600);
    } else {
      setStatus("failed");
      resetAfter(3000);
    }
  }

  const action = status === "copied"
    ? t("common.copied")
    : status === "failed"
      ? t("run.copyFailed")
      : t("common.copy");
  const accessibleLabel = label ? `${label}: ${action}` : action;

  return (
    <span className="technical-copy">
      <button
        type="button"
        className="hash-copy technical-copy-button"
        data-copy-status={status}
        aria-label={accessibleLabel}
        onClick={copy}
      >
        {action}
      </button>
      <span className="sr-only technical-copy-status" role="status" aria-live="polite">
        {status === "idle" ? "" : action}
      </span>
    </span>
  );
}

/**
 * Compact technical identifier with a keyboard-accessible disclosure and a
 * separate copy action. The complete value is mounted only after disclosure.
 */
export default function TechnicalValue({
  value,
  label,
  showLabel = Boolean(label),
  emptyLabel = "—",
}: {
  value: string | null | undefined;
  label?: string;
  showLabel?: boolean;
  emptyLabel?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const rawValueId = useId();

  if (!value) return <span className="muted">{emptyLabel}</span>;

  const shortValue = value.length <= 12 ? value : `${value.slice(0, 8)}…`;
  const disclosureLabel = label ? `${label}: ${shortValue}` : shortValue;

  return (
    <span className="hash-value technical-value">
      <button
        type="button"
        className="technical-value-disclosure"
        aria-label={disclosureLabel}
        aria-expanded={expanded}
        aria-controls={expanded ? rawValueId : undefined}
        onClick={() => setExpanded((current) => !current)}
      >
        {showLabel && label ? (
          <span className="technical-value-label">{label}</span>
        ) : (
          <code>{shortValue}</code>
        )}
      </button>
      {expanded ? (
        <span id={rawValueId} className="technical-value-expanded">
          <code className="technical-value-raw">{value}</code>
          <TechnicalCopyButton value={value} label={label} />
        </span>
      ) : null}
    </span>
  );
}
