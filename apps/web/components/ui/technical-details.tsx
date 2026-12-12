"use client";

import { TechnicalCopyButton } from "@/components/ui/technical-value";
import { useI18n } from "@/i18n/provider";

function renderValue(value: unknown): string {
  if (value === null || value === undefined) return "null";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return "[unserializable]";
  }
}

function serialize(value: unknown): string {
  if (typeof value === "string") return value;
  if (value instanceof Error) {
    return `${value.name}: ${value.message}`;
  }
  try {
    return JSON.stringify(value, null, 2) ?? String(value);
  } catch {
    return "[unserializable]";
  }
}

/** Structured key/value summary used before revealing raw technical data. */
export function KeyValues({ entries }: { entries: Array<[string, unknown]> }) {
  if (entries.length === 0) return null;
  return (
    <dl className="key-values">
      {entries.map(([key, value]) => (
        <div className="key-value-row" key={key}>
          <dt>{key}</dt>
          <dd>
            <code>{renderValue(value)}</code>
          </dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * Progressive disclosure for raw technical payloads. Collapsed by
 * default so safe summaries stay the primary presentation.
 */
export function TechnicalDetails({
  summary,
  value,
  entries,
  defaultOpen = false,
  showRawValue = false,
}: {
  summary?: string;
  value: unknown;
  entries?: Array<[string, unknown]>;
  defaultOpen?: boolean;
  showRawValue?: boolean;
}) {
  const { t } = useI18n();
  if (value === null || value === undefined) return null;
  const text = serialize(value);
  const summaryText = summary ?? t("common.technicalDetails");
  const hasStructuredEntries = entries !== undefined;
  return (
    <details className="technical-details" open={defaultOpen ? true : undefined}>
      <summary>{summaryText}</summary>
      <div className="technical-details-content">
        {entries !== undefined ? <KeyValues entries={entries} /> : <pre>{text}</pre>}
        {hasStructuredEntries && showRawValue ? <pre>{text}</pre> : null}
        <div className="technical-details-actions">
          <TechnicalCopyButton value={text} label={summaryText} />
        </div>
      </div>
    </details>
  );
}

export default TechnicalDetails;
