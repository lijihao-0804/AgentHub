"use client";

import { useEffect, useState } from "react";

import { useFrontendSession } from "@/components/providers/session-provider";
import Select from "@/components/ui/select";
import { useI18n } from "@/i18n/provider";
import {
  RESEARCH_SOURCE_PROFILES,
  readResearchProfilePreference,
  writeResearchProfilePreference,
  type ResearchSourceProfileKey,
} from "@/lib/research/profiles";

/**
 * Minimalist discipline & journal source profile selector for the Research workbench.
 * Uses the existing Select + artifact-card visual language with per-workspace persistence.
 */
export default function ResearchProfileSelector() {
  const { locale } = useI18n();
  const { workspaceId } = useFrontendSession();
  const [profileKey, setProfileKey] = useState<ResearchSourceProfileKey>("general");

  useEffect(() => {
    setProfileKey(readResearchProfilePreference(workspaceId));
  }, [workspaceId]);

  const isZh = locale === "zh-CN";
  const active =
    RESEARCH_SOURCE_PROFILES.find((item) => item.key === profileKey) ??
    RESEARCH_SOURCE_PROFILES[0];

  function handleChange(next: string) {
    const valid = RESEARCH_SOURCE_PROFILES.find((item) => item.key === next);
    if (!valid) return;
    setProfileKey(valid.key);
    writeResearchProfilePreference(workspaceId, valid.key);
  }

  return (
    <div className="artifact-card" aria-label={isZh ? "学科与期刊源设置" : "Research source profile"}>
      <div className="artifact-card-head">
        <div>
          <p className="artifact-card-meta">
            {isZh ? "优先源：" : "Priority: "}
            {isZh ? active.prioritySummaryZh : active.prioritySummaryEn}
          </p>
        </div>
        <Select
          value={profileKey}
          onChange={handleChange}
          aria-label={isZh ? "学科分类" : "Discipline profile"}
          options={RESEARCH_SOURCE_PROFILES.map((item) => ({
            value: item.key,
            label: isZh ? item.labelZh : item.labelEn,
          }))}
        />
      </div>
    </div>
  );
}
