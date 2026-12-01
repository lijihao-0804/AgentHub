"""Unit & Streamable-HTTP E2E tests for the 10-tool Literature MCP Server."""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import uvicorn

from apps.literature_mcp.fixture_client import FixtureOpenAlexClient
from apps.literature_mcp.server import create_app
from apps.literature_mcp.sources import (
    InstitutionalAccessConfig,
    build_institutional_access_hint,
    extract_html_sections,
    format_bibtex,
    parse_arxiv_atom,
    verify_single_citation,
)
from packages.core.config.settings import Settings
from packages.mcp.client import McpCallStatus, McpClientAdapter, McpConnectionTarget
from packages.mcp.models import McpAuthType
from scripts.bootstrap_local_mcp import validate_agent_tool_isolation


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def _running_asgi(app):
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task


def test_pure_literature_utilities_and_institutional_access() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>http://arxiv.org/abs/2406.12045v1</id>
        <title>Tau-bench: Tool-Agent-User Benchmark</title>
        <summary>Evaluates pass^k reliability.</summary>
        <published>2024-06-17T00:00:00Z</published>
        <author><name>Shunyu Yao</name></author>
        <arxiv:primary_category term="cs.AI"/>
      </entry>
    </feed>"""
    papers = parse_arxiv_atom(xml)
    assert len(papers) == 1
    assert papers[0]["paper_id"] == "arxiv:2406.12045v1"
    assert papers[0]["year"] == 2024
    assert papers[0]["venue"] == "arXiv:cs.AI"

    bib = format_bibtex(papers[0])
    assert "@misc{yao2024tau," in bib
    assert "Shunyu Yao" in bib

    html = (
        "<html><body><h2>Method</h2><p>"
        + ("We evaluate agents with state hashes. " * 4)
        + "</p><h2>Experiments</h2><p>"
        + ("Pass^8 drops below 25 percent on retail tasks. " * 4)
        + "</p></body></html>"
    )
    secs = extract_html_sections(html, requested_sections=["experiments"])
    assert len(secs) == 1
    assert secs[0]["heading"] == "Experiments"

    verified = verify_single_citation(
        {"title": "Tau-bench: Tool-Agent-User Benchmark", "year": 2024, "authors": ["Shunyu Yao"]},
        papers,
    )
    assert verified["status"] == "VERIFIED"

    wrong_year = verify_single_citation(
        {"title": "Tau-bench: Tool-Agent-User Benchmark", "year": 2026},
        papers,
    )
    assert wrong_year["status"] == "PARTIAL_MISMATCH"
    assert any("year_mismatch" in m for m in wrong_year["mismatches"])

    missing = verify_single_citation({"title": "NonExistent Quantum Cat 2099"}, papers)
    assert missing["status"] == "NOT_FOUND"

    hint = build_institutional_access_hint(
        doi="10.1016/j.artint.2024.104001",
        url="https://doi.org/10.1016/j.artint.2024.104001",
        config=InstitutionalAccessConfig(
            institution_name="Nanjing University",
            elsevier_api_key="test-key",
            ezproxy_prefix="https://proxy.example.edu/login?url=",
            vpn_portal_url="https://vpn.nju.edu.cn",
        ),
    )
    assert hint["institution"] == "Nanjing University"
    assert hint["elsevier_api_configured"] is True
    assert hint["vpn_portal_url"] == "https://vpn.nju.edu.cn"
    assert hint["proxied_url"].startswith("https://proxy.example.edu/login?url=")


@pytest.mark.asyncio
async def test_literature_mcp_all_10_tools_over_streamable_http() -> None:
    app = create_app(client=FixtureOpenAlexClient())
    adapter = McpClientAdapter(
        settings=Settings(environment="local", mcp_allow_private_targets=True)
    )
    async with _running_asgi(app) as url:
        target = McpConnectionTarget(
            connection_id=uuid4(),
            endpoint_url=url,
            auth_type=McpAuthType.NONE,
        )
        discovered = await adapter.discover_tools(target, None)
        names = {t.name for t in discovered.tools}
        assert len(names) == 10
        validate_agent_tool_isolation("research", [f"lit_{n}" for n in names])

        # 1. search_arxiv
        r_arxiv = await adapter.call_tool(
            target,
            None,
            tool_name="search_arxiv",
            arguments={"query": "Tau-bench", "category": "cs.AI", "limit": 5},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_arxiv.status == McpCallStatus.OK
        assert r_arxiv.data["structured_content"]["papers"][0]["paper_id"] == "arxiv:2406.12045"

        # 2. get_citations & get_references
        r_cit = await adapter.call_tool(
            target,
            None,
            tool_name="get_citations",
            arguments={"paper_id": "openalex:W4386729101", "limit": 5},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_cit.status == McpCallStatus.OK
        assert r_cit.data["structured_content"]["total"] >= 2

        r_ref = await adapter.call_tool(
            target,
            None,
            tool_name="get_references",
            arguments={"paper_id": "openalex:W4404510033", "limit": 5},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_ref.status == McpCallStatus.OK
        assert r_ref.data["structured_content"]["papers"][0]["paper_id"] == "openalex:W4401238891"

        # 3. fetch_paper_sections
        r_sec = await adapter.call_tool(
            target,
            None,
            tool_name="fetch_paper_sections",
            arguments={"paper_id": "arxiv:2406.12045", "sections": ["experiments"]},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_sec.status == McpCallStatus.OK
        assert r_sec.data["structured_content"]["fulltext_available"] is True
        assert "pass^8" in r_sec.data["structured_content"]["sections"][0]["text"]

        # 4. verify_citations (1 valid, 1 fake)
        r_ver = await adapter.call_tool(
            target,
            None,
            tool_name="verify_citations",
            arguments={
                "citations": [
                    {
                        "title": (
                            "Tau-bench: A Benchmark for Tool-Agent-User Interaction "
                            "in Real-World Domains"
                        ),
                        "year": 2024,
                    },
                    {"title": "Quantum Hyper-Agents in Nature 2026", "year": 2026},
                ]
            },
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_ver.status == McpCallStatus.OK
        ver_data = r_ver.data["structured_content"]
        assert ver_data["verified_count"] == 1
        assert ver_data["not_found_count"] == 1

        # 5. export_bibtex
        r_bib = await adapter.call_tool(
            target,
            None,
            tool_name="export_bibtex",
            arguments={"paper_ids": ["openalex:W4401238891", "arxiv:2401.18079"]},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_bib.status == McpCallStatus.OK
        assert r_bib.data["structured_content"]["entries_count"] == 2
        assert "@misc{" in r_bib.data["structured_content"]["bibtex"]

        # 6. get_topic_trend & search_europepmc
        r_trend = await adapter.call_tool(
            target,
            None,
            tool_name="get_topic_trend",
            arguments={"query": "KV cache", "year_from": 2022, "year_to": 2025},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_trend.status == McpCallStatus.OK
        assert len(r_trend.data["structured_content"]["yearly_counts"]) >= 2

        r_epmc = await adapter.call_tool(
            target,
            None,
            tool_name="search_europepmc",
            arguments={"query": "clinical decision support", "limit": 5},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_epmc.status == McpCallStatus.OK
        assert r_epmc.data["structured_content"]["papers"][0]["paper_id"] == "epmc:PMC11023456"
