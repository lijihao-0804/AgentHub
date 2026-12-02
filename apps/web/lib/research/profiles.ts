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

/**
 * Resolve a best-effort 1-click browser PDF download URL for a PaperCard.
 * Opens directly in the user's authenticated browser session (campus VPN / CARSI).
 */
export function resolveDirectPdfUrl(paper: {
  paper_id?: string | null;
  doi?: string | null;
  url?: string | null;
  venue?: string | null;
  pdf_url?: string | null;
}): string | null {
  const explicitPdf = (paper.pdf_url ?? "").trim();
  if (explicitPdf && /^https?:\/\//i.test(explicitPdf)) {
    return explicitPdf;
  }
  const pid = (paper.paper_id ?? "").trim();
  const url = (paper.url ?? "").trim();
  const venue = (paper.venue ?? "").trim().toLowerCase();
  const doi = (paper.doi ?? "")
    .trim()
    .replace(/^https?:\/\/(dx\.)?doi\.org\//i, "");

  if (pid.toLowerCase().startsWith("arxiv:")) {
    return `https://arxiv.org/pdf/${encodeURIComponent(pid.slice(6))}.pdf`;
  }
  if (pid.toLowerCase().startsWith("epmc:pmc")) {
    const pmcid = pid.split(":")[1]?.toUpperCase();
    if (pmcid) {
      return `https://europepmc.org/backend/ptpmcrender.fcgi?accid=${encodeURIComponent(pmcid)}&blobtype=pdf`;
    }
  }
  if (url.includes("openreview.net/forum?id=")) {
    const id = url.split("openreview.net/forum?id=")[1]?.split("&")[0];
    if (id) return `https://openreview.net/pdf?id=${encodeURIComponent(id)}`;
  }
  if (doi) {
    const low = doi.toLowerCase();
    if (low.startsWith("10.1038/")) {
      return `https://www.nature.com/articles/${doi.slice(8)}.pdf`;
    }
    if (low.startsWith("10.1007/")) {
      return `https://link.springer.com/content/pdf/${doi}.pdf`;
    }
    if (low.startsWith("10.18653/v1/")) {
      const raw = doi.slice(12);
      const aclId = /^[a-z]\d{2}-\d{4}$/i.test(raw) ? raw.toUpperCase() : raw;
      return `https://aclanthology.org/${aclId}.pdf`;
    }
    if (low.startsWith("10.1101/")) {
      const lowUrl = url.toLowerCase();
      if (lowUrl.includes("medrxiv.org") || venue.includes("medrxiv")) {
        return `https://www.medrxiv.org/content/${doi}v1.full.pdf`;
      }
      if (lowUrl.includes("biorxiv.org") || venue.includes("biorxiv")) {
        return `https://www.biorxiv.org/content/${doi}v1.full.pdf`;
      }
      return null;
    }
    if (low.startsWith("10.1021/")) {
      return `https://pubs.acs.org/doi/pdf/${doi}`;
    }
    if (low.startsWith("10.1002/")) {
      return `https://onlinelibrary.wiley.com/doi/pdfdirect/${doi}?download=true`;
    }
    if (low.startsWith("10.1126/")) {
      return `https://www.science.org/doi/pdf/${doi}`;
    }
    if (low.startsWith("10.1145/")) {
      return `https://dl.acm.org/doi/pdf/${doi}`;
    }
    if (low.includes("arxiv.")) {
      const aid = low.split("arxiv.")[1];
      if (aid) return `https://arxiv.org/pdf/${aid}.pdf`;
    }
  }
  if (url && /\.pdf(\?|$)/i.test(url)) {
    return url;
  }
  return null;
}
