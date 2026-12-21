"""Discipline research profiles resolve to observably different source orders."""

from apps.literature_mcp.profiles import (
    get_research_profile,
    resolve_download_order,
    resolve_source_order,
)


def test_cs_ai_and_biomed_have_different_source_order() -> None:
    cs = resolve_source_order("cs_ai")
    biomed = resolve_source_order("biomed")
    # Same query, different discipline -> observably different order.
    assert cs[0] == "arxiv" and "openreview" in cs
    assert biomed[0] == "europepmc" and "pmc" in biomed
    assert cs[0] != biomed[0]
    assert cs != biomed


def test_other_disciplines_and_default() -> None:
    assert resolve_source_order("general")[0] == "openalex"
    assert resolve_source_order("materials_energy")[0] == "nature"
    # Unknown profile falls back to general.
    assert resolve_source_order("not-a-profile") == resolve_source_order("general")


def test_download_order_follows_discipline_priority() -> None:
    assert resolve_download_order("cs_ai")[0] == "arxiv"
    assert resolve_download_order("biomed")[0] == "europepmc"
    assert resolve_download_order("cs_ai") == get_research_profile("cs_ai").source_priority


def test_profile_labels_and_keys() -> None:
    for key in ("general", "cs_ai", "materials_energy", "biomed", "physics_math"):
        profile = get_research_profile(key)
        assert profile.key == key
        assert profile.source_priority  # non-empty ordering


def test_trusted_profile_binding_accepts_whitelist_and_drops_unknown() -> None:
    from apps.literature_mcp.server import _trusted_research_profile, bind_research_profile

    assert _trusted_research_profile() is None
    with bind_research_profile("cs_ai"):
        assert _trusted_research_profile() == "cs_ai"
    with bind_research_profile("biomed"):
        assert _trusted_research_profile() == "biomed"
    # A non-whitelisted value is dropped, never trusted.
    with bind_research_profile("evil_profile"):
        assert _trusted_research_profile() is None
    assert _trusted_research_profile() is None


def test_multi_source_search_order_differs_by_discipline() -> None:
    import asyncio

    from apps.literature_mcp.fixture_client import FixtureOpenAlexClient
    from apps.literature_mcp.server import _search

    client = FixtureOpenAlexClient()
    cs = asyncio.run(
        _search(
            client,
            client,
            {"query": "agent evaluation", "research_profile": "cs_ai", "limit": 5},
        )
    )
    biomed = asyncio.run(
        _search(
            client,
            client,
            {"query": "agent evaluation", "research_profile": "biomed", "limit": 5},
        )
    )
    # Same query, different discipline -> the first source actually searched differs.
    assert cs["sources_searched"][0] == "arxiv"
    assert biomed["sources_searched"][0] == "europepmc"
    assert cs["source_order"] != biomed["source_order"]




def test_shared_catalog_preserves_the_literature_mcp_api():
    from apps.literature_mcp import profiles
    from packages.knowledge import research_profiles

    assert profiles.__all__ == research_profiles.__all__
    for name in profiles.__all__:
        assert getattr(profiles, name) is getattr(research_profiles, name)
