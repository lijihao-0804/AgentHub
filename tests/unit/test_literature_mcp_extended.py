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
    build_one_click_download_links,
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

    ieee_links = build_one_click_download_links(
        doi="10.1109/CVPR.2016.90", ieee_arnumber="7780459"
    )
    assert any("stamp.jsp?tp=&arnumber=7780459" in item["url"] for item in ieee_links)

    acs_links = build_one_click_download_links(
        doi="10.1021/jacs.4c00001", oa_pdf_url="https://arxiv.org/pdf/2401.00001.pdf"
    )
    assert acs_links[0]["label"] == "Open Access PDF"
    assert any("pubs.acs.org/doi/pdf/" in item["url"] for item in acs_links)

    acl_links = build_one_click_download_links(doi="10.18653/v1/N19-1423")
    assert any("aclanthology.org/N19-1423.pdf" in item["url"] for item in acl_links)

    biorxiv_links = build_one_click_download_links(doi="10.1101/2024.01.01.123456")
    assert any("biorxiv.org/content/" in item["url"] for item in biorxiv_links)

    or_links = build_one_click_download_links(
        doi=None, paper_url="https://openreview.net/forum?id=AbCdEf123"
    )
    assert or_links[0]["url"] == "https://openreview.net/pdf?id=AbCdEf123"

    from packages.knowledge.literature_library import classify_paper_taxonomy

    mat = classify_paper_taxonomy(
        {
            "title": "Stable anode-free sodium batteries enabled by controlled oligomerization",
            "venue": "Nature Energy",
            "year": 2026,
        },
        research_profile="materials_energy",
    )
    assert mat["collection"] == "battery-energy-storage"
    assert mat["method_category"] == "experimental"

    # Download safety: path traversal neutralization in filename builder
    from apps.literature_mcp.sources import build_safe_pdf_filename

    safe = build_safe_pdf_filename(title="../../etc/passwd; rm -rf /", year=2026)
    assert "/" not in safe and "\\" not in safe and ".." not in safe
    assert safe.startswith("2026_") and safe.endswith(".pdf")


@pytest.mark.asyncio
async def test_literature_mcp_all_10_tools_over_streamable_http() -> None:
    from apps.literature_mcp.server import sign_workspace_context

    test_secret = "test-literature-context-secret"
    app = create_app(client=FixtureOpenAlexClient(), context_secret=test_secret)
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
        assert len(names) == 16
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

        # 7. Governed library save -> list -> RAG ingest -> section-grounded query
        ws1_headers = {
            "X-AgentHub-Workspace-Id": "ws-nju-1",
            "X-AgentHub-Context-Signature": sign_workspace_context("ws-nju-1", test_secret),
        }
        r_save = await adapter.call_tool(
            target,
            None,
            tool_name="save_paper_to_library",
            arguments={
                "paper_id": "arxiv:2406.12045",
                "reading_status": "reading",
                "notes": "Key pass^k benchmark for agent reliability.",
            },
            timeout_seconds=10.0,
            max_result_bytes=65536,
            context_headers=ws1_headers,
        )
        assert r_save.status == McpCallStatus.OK
        saved = r_save.data["structured_content"]["paper"]
        assert saved["collection"] == "agent-evaluation"
        assert saved["reading_status"] == "reading"
        assert saved["sections_count"] >= 2

        # Workspace isolation: another workspace sees 0 papers
        r_other = await adapter.call_tool(
            target,
            None,
            tool_name="list_library_papers",
            arguments={},
            timeout_seconds=10.0,
            max_result_bytes=65536,
            context_headers={
                "X-AgentHub-Workspace-Id": "ws-other",
                "X-AgentHub-Context-Signature": sign_workspace_context("ws-other", test_secret),
            },
        )
        assert r_other.data["structured_content"]["total"] == 0

        r_ing = await adapter.call_tool(
            target,
            None,
            tool_name="ingest_paper_to_rag",
            arguments={"paper_id": "arxiv:2406.12045"},
            timeout_seconds=10.0,
            max_result_bytes=65536,
            context_headers=ws1_headers,
        )
        assert r_ing.status == McpCallStatus.OK
        assert r_ing.data["structured_content"]["chunks_indexed"] >= 4

        r_rag = await adapter.call_tool(
            target,
            None,
            tool_name="query_library_rag",
            arguments={
                "query": "pass^8 retail reliability",
                "collection": "agent-evaluation",
                "top_k": 3,
            },
            timeout_seconds=10.0,
            max_result_bytes=65536,
            context_headers=ws1_headers,
        )
        assert r_rag.status == McpCallStatus.OK
        hits = r_rag.data["structured_content"]["evidence"]
        assert len(hits) >= 1
        assert hits[0]["locator"].startswith("[arxiv:2406.12045 |")

        # 8. download_paper_pdf
        r_dl = await adapter.call_tool(
            target,
            None,
            tool_name="download_paper_pdf",
            arguments={"paper_id": "arxiv:2406.12045"},
            timeout_seconds=10.0,
            max_result_bytes=65536,
        )
        assert r_dl.status == McpCallStatus.OK
        assert r_dl.data["structured_content"]["status"] == "DOWNLOADED"
        assert r_dl.data["structured_content"]["saved_path"].endswith(".pdf")


@pytest.mark.asyncio
async def test_governed_knowledge_base_bridge_enforces_rbac_and_structural_chunking() -> None:
    from types import SimpleNamespace

    from packages.core.errors.exceptions import AgentHubError
    from packages.core.execution_context.models import (
        OrganizationContext,
        PrincipalContext,
        WorkspaceExecutionContext,
    )
    from packages.knowledge.chunking_policy import ChunkingStrategy
    from packages.knowledge.literature_library import (
        LiteratureLibraryStore,
        ingest_saved_paper_into_knowledge_base,
    )

    ws_id = uuid4()
    kb_id = uuid4()
    lib = LiteratureLibraryStore(":memory:")
    lib.save_paper(
        workspace_id=str(ws_id),
        paper={
            "paper_id": "arxiv:2406.12045",
            "title": "Tau-bench",
            "authors": ["Shunyu Yao"],
            "year": 2024,
            "abstract": "Evaluates agent reliability.",
        },
        sections=[{"heading": "Experiments", "text": "pass^8 drops below 25%."}],
    )

    # 1. Missing knowledge_create permission -> rejected by KnowledgeService RBAC
    readonly_ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r1", trace_id="t1", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
        workspace_id=str(ws_id),
        workspace_role="VIEWER",
        permissions=frozenset({"knowledge_read"}),
    )
    with pytest.raises(AgentHubError):
        await ingest_saved_paper_into_knowledge_base(
            session=None,
            context=readonly_ctx,
            knowledge_base_id=kb_id,
            library=lib,
            paper_id="arxiv:2406.12045",
            blob_store=None,  # type: ignore[arg-type]
            queue=None,  # type: ignore[arg-type]
        )

    # 2. Authorized context -> delegates to KnowledgeService with ChunkingStrategy.STRUCTURAL
    captured: dict[str, object] = {}

    class _FakeKnowledgeService:
        async def upload_document(self, _session, **kwargs):
            captured["filename"] = kwargs["filename"]
            captured["media_type"] = kwargs["media_type"]
            captured["chunking_strategy"] = kwargs["chunking_strategy"]
            body = b"".join([c async for c in kwargs["chunks"]])
            captured["markdown"] = body.decode("utf-8")
            return (
                SimpleNamespace(id=uuid4()),
                SimpleNamespace(id=uuid4()),
                SimpleNamespace(id=uuid4()),
            )

    writer_ctx = WorkspaceExecutionContext(
        organization=readonly_ctx.organization,
        workspace_id=str(ws_id),
        workspace_role="EDITOR",
        permissions=frozenset({"knowledge_create", "knowledge_edit", "knowledge_read"}),
    )
    res = await ingest_saved_paper_into_knowledge_base(
        session=None,
        context=writer_ctx,
        knowledge_base_id=kb_id,
        library=lib,
        paper_id="arxiv:2406.12045",
        blob_store=None,  # type: ignore[arg-type]
        queue=None,  # type: ignore[arg-type]
        knowledge_service=_FakeKnowledgeService(),  # type: ignore[arg-type]
    )
    assert captured["media_type"] == "text/markdown"
    assert captured["chunking_strategy"] == ChunkingStrategy.STRUCTURAL
    assert "## Experiments" in str(captured["markdown"])
    assert res["chunks_indexed"] >= 3
    assert res["rag_knowledge_base_id"] == str(kb_id)
