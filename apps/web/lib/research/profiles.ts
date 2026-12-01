export type ResearchSourceProfileKey =
  | "general"
  | "cs_ai"
  | "materials_energy"
  | "biomed"
  | "physics_math";

export type ResearchSourceProfile = {
  key: ResearchSourceProfileKey;
  labelZh: string;
  labelEn: string;
  prioritySummaryZh: string;
  prioritySummaryEn: string;
};

export const RESEARCH_SOURCE_PROFILES: readonly ResearchSourceProfile[] = [
  {
    key: "general",
    labelZh: "通用综合",
    labelEn: "General",
    prioritySummaryZh: "OpenAlex → CrossRef → arXiv → Unpaywall",
    prioritySummaryEn: "OpenAlex → CrossRef → arXiv → Unpaywall",
  },
  {
    key: "cs_ai",
    labelZh: "计算机与 AI",
    labelEn: "CS & AI",
    prioritySummaryZh: "arXiv → OpenReview → ACL / PMLR / CVF → IEEE / ACM",
    prioritySummaryEn: "arXiv → OpenReview → ACL / PMLR / CVF → IEEE / ACM",
  },
  {
    key: "materials_energy",
    labelZh: "材料、能源与化学",
    labelEn: "Materials & Energy",
    prioritySummaryZh: "Nature → Elsevier → Springer → ChemRxiv → ACS / Wiley / RSC",
    prioritySummaryEn: "Nature → Elsevier → Springer → ChemRxiv → ACS / Wiley / RSC",
  },
  {
    key: "biomed",
    labelZh: "生物医学",
    labelEn: "Biomedicine",
    prioritySummaryZh: "Europe PMC → PMC 全文 → bioRxiv / medRxiv → Nature / Cell",
    prioritySummaryEn: "Europe PMC → PMC PDF → bioRxiv / medRxiv → Nature / Cell",
  },
  {
    key: "physics_math",
    labelZh: "物理与数学",
    labelEn: "Physics & Math",
    prioritySummaryZh: "arXiv → Nature Physics → Springer → Elsevier → APS",
    prioritySummaryEn: "arXiv → Nature Physics → Springer → Elsevier → APS",
  },
] as const;

const STORAGE_PREFIX = "agenthub.research.sourceProfile";

function storageKey(workspaceId: string | null | undefined): string {
  return `${STORAGE_PREFIX}:${workspaceId || "default"}`;
}

export function readResearchProfilePreference(
  workspaceId: string | null | undefined,
): ResearchSourceProfileKey {
  if (typeof window === "undefined") return "general";
  try {
    const raw = window.localStorage.getItem(storageKey(workspaceId));
    if (RESEARCH_SOURCE_PROFILES.some((item) => item.key === raw)) {
      return raw as ResearchSourceProfileKey;
    }
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
  return "general";
}

export function writeResearchProfilePreference(
  workspaceId: string | null | undefined,
  key: ResearchSourceProfileKey,
): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKey(workspaceId), key);
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
}
