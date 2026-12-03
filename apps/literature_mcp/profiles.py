"""Discipline-specific research source profiles & literature taxonomies.

Allows users (and the Research Agent) to select a scholarly discipline profile
(e.g. ``cs_ai``, ``materials_energy``, ``biomed``, ``physics_math``, ``general``)
that governs:
1. Preferred scholarly search sources and journal/conference priorities;
2. PDF download & one-click link ordering;
3. Domain-aware automatic categorization in ``LiteratureLibraryStore``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ResearchSourceProfile:
    key: str
    label_zh: str
    label_en: str
    description_zh: str
    description_en: str
    source_priority: tuple[str, ...]
    featured_venues: tuple[str, ...]
    # (collection, method_category, keywords)
    taxonomy_rules: tuple[tuple[str, str, tuple[str, ...]], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label_zh": self.label_zh,
            "label_en": self.label_en,
            "description_zh": self.description_zh,
            "description_en": self.description_en,
            "source_priority": list(self.source_priority),
            "featured_venues": list(self.featured_venues),
        }


RESEARCH_SOURCE_PROFILES: dict[str, ResearchSourceProfile] = {
    "general": ResearchSourceProfile(
        key="general",
        label_zh="通用综合",
        label_en="General / Cross-Disciplinary",
        description_zh="覆盖 OpenAlex、CrossRef、arXiv 与 Unpaywall 开放获取的通用学术检索。",
        description_en="Broad scholarly coverage across OpenAlex, CrossRef, arXiv, and Unpaywall.",
        source_priority=("openalex", "crossref", "arxiv", "unpaywall", "nature", "elsevier"),
        featured_venues=("Nature", "Science", "PNAS", "arXiv", "OpenAlex"),
        taxonomy_rules=(),
    ),
    "cs_ai": ResearchSourceProfile(
        key="cs_ai",
        label_zh="计算机与 AI",
        label_en="Computer Science & AI",
        description_zh="优先 arXiv、OpenReview、ACL Anthology、PMLR、CVF 及 IEEE/ACM 顶会。",
        description_en="Prioritizes arXiv, OpenReview, ACL Anthology, PMLR, CVF, IEEE & ACM.",
        source_priority=(
            "arxiv",
            "openreview",
            "acl_anthology",
            "pmlr",
            "cvf",
            "ieee",
            "acm",
            "openalex",
        ),
        featured_venues=(
            "NeurIPS",
            "ICLR",
            "ICML",
            "ACL",
            "CVPR",
            "SOSP",
            "IEEE TPAMI",
            "arXiv cs.AI/cs.CL",
        ),
        taxonomy_rules=(
            (
                "agent-evaluation",
                "benchmark",
                (
                    "tau-bench",
                    "benchmark",
                    "agent evaluation",
                    "pass^k",
                    "inspect ai",
                    "trajectory",
                ),
            ),
            (
                "kv-cache-inference",
                "systems",
                (
                    "kv cache",
                    "pagedattention",
                    "kvquant",
                    "quantization",
                    "long-context",
                    "serving",
                ),
            ),
            (
                "rag-knowledge",
                "framework",
                ("retrieval-augmented", "rag", "citation grounding", "paperqa", "rerank"),
            ),
            (
                "foundation-models",
                "architecture",
                ("transformer", "pre-training", "bert", "residual learning", "diffusion", "moe"),
            ),
        ),
    ),
    "materials_energy": ResearchSourceProfile(
        key="materials_energy",
        label_zh="材料、能源与化学",
        label_en="Materials, Energy & Chemistry",
        description_zh="优先 Nature 全系、Elsevier、Springer、ChemRxiv 及 ACS/Wiley/RSC 一键直达。",
        description_en="Prioritizes Nature, Elsevier, Springer, ChemRxiv, and ACS/Wiley/RSC.",
        source_priority=(
            "nature",
            "elsevier",
            "springer",
            "chemrxiv",
            "unpaywall",
            "acs",
            "wiley",
            "rsc",
        ),
        featured_venues=(
            "Nature Energy",
            "Nature Materials",
            "Joule",
            "Advanced Materials",
            "JACS",
            "Energy & Environmental Science",
            "ChemRxiv",
        ),
        taxonomy_rules=(
            (
                "battery-energy-storage",
                "experimental",
                (
                    "battery",
                    "batteries",
                    "sodium",
                    "lithium",
                    "anode-free",
                    "electrolyte",
                    "cathode",
                    "solid-state",
                    "oligomerization",
                ),
            ),
            (
                "catalysis-electrochemistry",
                "experimental",
                (
                    "catalysis",
                    "electrocatalyst",
                    "hydrogen evolution",
                    "co2 reduction",
                    "fuel cell",
                ),
            ),
            (
                "photovoltaics-perovskite",
                "experimental",
                ("perovskite", "solar cell", "photovoltaic", "optoelectronic"),
            ),
            (
                "computational-materials",
                "simulation",
                ("dft", "density functional", "molecular dynamics", "crystal graph", "matbench"),
            ),
        ),
    ),
    "biomed": ResearchSourceProfile(
        key="biomed",
        label_zh="生物医学与生命科学",
        label_en="Biomedicine & Life Sciences",
        description_zh="优先 Europe PMC、PMC 全文、bioRxiv/medRxiv、Nature 及 Cell/Lancet。",
        description_en="Prioritizes Europe PMC, PMC PDFs, bioRxiv/medRxiv, Nature, and Cell.",
        source_priority=(
            "europepmc",
            "pmc",
            "biorxiv",
            "medrxiv",
            "nature",
            "elsevier",
            "unpaywall",
        ),
        featured_venues=(
            "Nature Medicine",
            "Cell",
            "The Lancet",
            "NPJ Digital Medicine",
            "bioRxiv",
            "medRxiv",
            "Europe PMC",
        ),
        taxonomy_rules=(
            (
                "clinical-ai",
                "survey",
                ("clinical", "medical", "ehr", "biomedical", "pubmed", "systematic review"),
            ),
            (
                "genomics-proteomics",
                "experimental",
                (
                    "genome",
                    "crispr",
                    "protein folding",
                    "alphafold",
                    "single-cell",
                    "transcriptome",
                ),
            ),
            (
                "drug-discovery",
                "computational",
                ("drug discovery", "molecular docking", "ligand", "qsar", "pharmacokinetics"),
            ),
        ),
    ),
    "physics_math": ResearchSourceProfile(
        key="physics_math",
        label_zh="物理与数学",
        label_en="Physics & Mathematics",
        description_zh="优先 arXiv、Nature Physics、Springer、Elsevier、APS/SciPost。",
        description_en="Prioritizes arXiv, Nature Physics, Springer, Elsevier, and APS/SciPost.",
        source_priority=("arxiv", "nature", "springer", "elsevier", "unpaywall", "openalex"),
        featured_venues=("PRL", "Nature Physics", "PRX", "SciPost", "arXiv quant-ph/cond-mat"),
        taxonomy_rules=(
            (
                "quantum-physics",
                "theoretical",
                ("quantum", "entanglement", "qubit", "topological", "hamiltonian"),
            ),
            (
                "condensed-matter",
                "experimental",
                ("superconductor", "graphene", "spintronics", "ferromagnetic"),
            ),
        ),
    ),
}


def get_research_profile(profile_key: str | None) -> ResearchSourceProfile:
    key = (profile_key or "general").strip().lower()
    return RESEARCH_SOURCE_PROFILES.get(key, RESEARCH_SOURCE_PROFILES["general"])


def list_research_profiles() -> list[dict[str, Any]]:
    return [p.to_dict() for p in RESEARCH_SOURCE_PROFILES.values()]


def resolve_source_order(profile_key: str | None) -> tuple[str, ...]:
    """Ordered scholarly sources for a discipline (multi-source search priority)."""
    return get_research_profile(profile_key).source_priority


def resolve_download_order(profile_key: str | None) -> tuple[str, ...]:
    """Ordered candidate sources for PDF / one-click download.

    Uses the discipline's source priority so ``cs_ai`` tries arXiv/OpenReview
    before IEEE/ACM, while ``biomed`` tries Europe PMC first.
    """
    return get_research_profile(profile_key).source_priority


__all__ = [
    "RESEARCH_SOURCE_PROFILES",
    "ResearchSourceProfile",
    "get_research_profile",
    "list_research_profiles",
    "resolve_download_order",
    "resolve_source_order",
]
