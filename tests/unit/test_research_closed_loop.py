"""Research closed loop: search -> save(archive) -> sections -> BibTeX, workspace-isolated."""

from __future__ import annotations

import asyncio

from apps.literature_mcp.fixture_client import FixtureOpenAlexClient
from apps.literature_mcp.server import (
    _export_bibtex,
    _fetch_sections,
    _list_library,
    _save_to_library,
    _search,
    bind_trusted_workspace,
)
from apps.literature_mcp.sources import InstitutionalAccessConfig
from packages.knowledge.literature_library import LiteratureLibraryStore

PAPER_ID = "arxiv:2406.12045"  # Tau-bench fixture paper


def test_research_closed_loop_and_workspace_isolation(tmp_path) -> None:
    async def run():
        fx = FixtureOpenAlexClient()
        library = LiteratureLibraryStore(str(tmp_path / "lib.sqlite3"))
        inst = InstitutionalAccessConfig.from_env()

        search = await _search(
            fx, fx, {"query": "agent tool use benchmark", "research_profile": "cs_ai", "limit": 5}
        )
        sections = await _fetch_sections(fx, fx, inst, {"paper_id": PAPER_ID})

        with bind_trusted_workspace("ws-A"):
            await _save_to_library(
                fx, fx, inst, library,
                {"paper_id": PAPER_ID, "research_profile": "cs_ai", "fetch_sections": True},
            )
            listed_a = _list_library(library, {"limit": 50})
        with bind_trusted_workspace("ws-B"):
            listed_b = _list_library(library, {"limit": 50})

        bibtex = await _export_bibtex(fx, fx, {"paper_ids": [PAPER_ID]})
        return search, sections, listed_a, listed_b, bibtex

    search, sections, listed_a, listed_b, bibtex = asyncio.run(run())

    # search drove a discipline order and returned a paper to save
    assert search["research_profile"] == "cs_ai"
    assert search["papers"], "search returned at least one paper"
    # section/page/table localization produced section text
    assert sections["sections"], "sections localized"
    # one-click archive is workspace-isolated
    assert listed_a["total"] == 1 and listed_b["total"] == 0
    saved = listed_a["papers"][0]
    assert saved["paper_id"] == PAPER_ID
    # BibTeX export is traceable back to the saved paper's title
    assert bibtex["entries_count"] == 1
    assert bibtex["not_found_ids"] == []
    assert saved["title"] in bibtex["bibtex"]
    assert "@" in bibtex["bibtex"]
