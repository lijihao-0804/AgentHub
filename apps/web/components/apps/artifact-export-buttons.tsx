"use client";

import { useLayoutEffect, useRef, useState } from "react";

import { InlineError } from "@/components/ui/states";
import { useWorkspaceMutation } from "@/hooks/use-workspace-data";
import { useI18n } from "@/i18n/provider";
import { downloadArtifactExport, type ArtifactExportFormat } from "@/lib/api/artifacts";

const DEFAULT_FORMATS: ArtifactExportFormat[] = ["md", "docx", "csv"];

export default function ArtifactExportButtons({
  artifactId,
  formats = DEFAULT_FORMATS,
}: {
  artifactId: string;
  formats?: ArtifactExportFormat[];
}) {
  const { t } = useI18n();
  const mutation = useWorkspaceMutation(`artifact-export:${artifactId}`);
  const [activeFormat, setActiveFormat] = useState<ArtifactExportFormat | null>(null);
  const download = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => download.current?.abort(), [artifactId]);

  async function runExport(format: ArtifactExportFormat) {
    if (download.current) return;
    const controller = new AbortController();
    download.current = controller;
    setActiveFormat(format);
    try {
      await mutation.run(async (auth) => {
        await downloadArtifactExport(auth, artifactId, format, controller.signal);
        return true;
      });
    } finally {
      download.current = null;
      setActiveFormat(null);
    }
  }

  function labelFor(format: ArtifactExportFormat): string {
    if (mutation.pending && activeFormat === format) {
      return t("appThread.artifactTools.exporting");
    }
    if (format === "md") return t("appThread.artifactTools.exportMd");
    if (format === "docx") return t("appThread.artifactTools.exportDocx");
    return t("appThread.artifactTools.exportCsv");
  }

  return (
    <div className="artifact-export-bar">
      <div className="artifact-card-actions">
        {formats.map((format) => (
          <button
            key={format}
            type="button"
            className="button button-ghost"
            onClick={() => void runExport(format)}
            disabled={mutation.pending}
          >
            {labelFor(format)}
          </button>
        ))}
      </div>
      <InlineError error={mutation.error} fallback={t("errors.requestFailed")} />
    </div>
  );
}
