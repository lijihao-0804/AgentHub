"""Compatibility imports for the shared research source catalog."""

from packages.knowledge.research_profiles import (
    RESEARCH_SOURCE_PROFILES,
    ResearchSourceProfile,
    get_research_profile,
    list_research_profiles,
    resolve_download_order,
    resolve_source_order,
)

__all__ = [
    "RESEARCH_SOURCE_PROFILES",
    "ResearchSourceProfile",
    "get_research_profile",
    "list_research_profiles",
    "resolve_download_order",
    "resolve_source_order",
]
