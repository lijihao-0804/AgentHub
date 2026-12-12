"use client";

import TechnicalValue from "@/components/ui/technical-value";

/** Backward-compatible hash/id wrapper around the shared technical value. */
export default function HashValue({ value, label }: { value: string | null | undefined; label?: string }) {
  return <TechnicalValue value={value} label={label} />;
}

/** Inline confirmation area for destructive/freezing mutations. */
export function InlineConfirm({
  title,
  text,
  confirmLabel,
  pendingLabel,
  cancelLabel,
  onConfirm,
  onCancel,
  pending,
}: {
  title: string;
  text: string;
  confirmLabel: string;
  pendingLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
  pending: boolean;
}) {
  return (
    <div className="inline-confirm" role="alertdialog" aria-label={title}>
      <p className="state-title">{title}</p>
      <p className="state-hint">{text}</p>
      <div className="inline-confirm-actions">
        <button type="button" className="button button-danger" onClick={onConfirm} disabled={pending}>
          {pending ? pendingLabel : confirmLabel}
        </button>
        <button type="button" className="button button-ghost" onClick={onCancel} disabled={pending}>
          {cancelLabel}
        </button>
      </div>
    </div>
  );
}
