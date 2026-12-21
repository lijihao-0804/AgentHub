"""Tool registration for the Literature MCP Server (10 READ-only research tools).

Tools:
1. search_papers        - OpenAlex scholarly metadata search
2. get_paper            - OpenAlex single-work detail (with institutional access hint)
3. search_arxiv         - arXiv preprint search (category & recency sorting)
4. get_citations        - Downstream papers citing a work (OpenAlex citation graph)
5. get_references       - Upstream works referenced by a paper (OpenAlex references)
6. export_bibtex        - Zero-hallucination BibTeX export from verified paper IDs
7. fetch_paper_sections - Full-text section extraction (arXiv HTML / Elsevier API)
8. verify_citations     - Citation fact-checker (VERIFIED / PARTIAL_MISMATCH / NOT_FOUND)
9. get_topic_trend      - Yearly publication counts & representative works
10. search_europepmc    - Biomedical & life-sciences search via Europe PMC

All 10 tools are READ (effect=READ / risk=LOW / approval_policy=NEVER).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import mcp_types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server

from apps.literature_mcp.openalex import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_QUERY_CHARS,
    MIN_LIMIT,
    OPENALEX_BASE_URL,
    SOURCE,
    OpenAlexClient,
    OpenAlexError,
    clamp_limit,
    normalize_paper,
    normalize_search_result,
    parse_paper_id,
)
from apps.literature_mcp.profiles import (
    RESEARCH_SOURCE_PROFILES,
    get_research_profile,
    list_research_profiles,
    resolve_download_order,
    resolve_source_order,
)
from apps.literature_mcp.sources import (
    ExternalScholarlySources,
    InstitutionalAccessConfig,
    build_institutional_access_hint,
    format_bibtex,
    parse_arxiv_id,
    verify_single_citation,
)
from packages.knowledge.literature_library import (
    ALLOWED_READING_STATUSES,
    LiteratureLibraryStore,
    ReadingStatus,
    SaveOutcomeUnknown,
    SaveRejected,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "literature-mcp"
SERVER_VERSION = "0.2.0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8931
DEFAULT_PATH = "/mcp"
DEFAULT_MAILTO = "agenthub@example.com"

SEARCH_PAPERS = "search_papers"
GET_PAPER = "get_paper"
SEARCH_ARXIV = "search_arxiv"
GET_CITATIONS = "get_citations"
GET_REFERENCES = "get_references"
EXPORT_BIBTEX = "export_bibtex"
FETCH_PAPER_SECTIONS = "fetch_paper_sections"
VERIFY_CITATIONS = "verify_citations"
GET_TOPIC_TREND = "get_topic_trend"
SEARCH_EUROPEPMC = "search_europepmc"
SAVE_PAPER_TO_LIBRARY = "save_paper_to_library"
LIST_LIBRARY_PAPERS = "list_library_papers"
INGEST_PAPER_TO_RAG = "ingest_paper_to_rag"
QUERY_LIBRARY_RAG = "query_library_rag"
DOWNLOAD_PAPER_PDF = "download_paper_pdf"
LIST_RESEARCH_PROFILES = "list_research_profiles"

SEARCH_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "year_from": {"type": "integer"},
        "year_to": {"type": "integer"},
        "limit": {
            "type": "integer",
            "minimum": MIN_LIMIT,
            "maximum": MAX_LIMIT,
            "default": DEFAULT_LIMIT,
        },
        "research_profile": {
            "type": "string",
            "enum": ["general", "cs_ai", "materials_energy", "biomed", "physics_math"],
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}

GET_PAPER_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"paper_id": {"type": "string"}},
    "required": ["paper_id"],
    "additionalProperties": False,
}

SEARCH_ARXIV_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "category": {
            "type": "string",
            "description": "Optional arXiv category such as cs.AI, cs.CL, cs.LG.",
        },
        "sort_by": {
            "type": "string",
            "enum": ["relevance", "submittedDate"],
            "default": "relevance",
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
    },
    "required": ["query"],
    "additionalProperties": False,
}

CITATION_GRAPH_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {
            "type": "string",
            "description": "OpenAlex paper id, e.g. 'openalex:W4386729101'.",
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
    },
    "required": ["paper_id"],
    "additionalProperties": False,
}

EXPORT_BIBTEX_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_ids": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 20,
            "description": "Verified paper IDs ('openalex:W...' or 'arxiv:...').",
        }
    },
    "required": ["paper_ids"],
    "additionalProperties": False,
}

FETCH_SECTIONS_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {
            "type": "string",
            "description": "Paper ID ('arxiv:2406.12045' or 'openalex:W...').",
        },
        "sections": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional section keywords (e.g. ['method', 'experiments']).",
        },
    },
    "required": ["paper_id"],
    "additionalProperties": False,
}

VERIFY_CITATIONS_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "citations": {
            "type": "array",
            "minItems": 1,
            "maxItems": 15,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "authors": {"type": "array", "items": {"type": "string"}},
                    "year": {"type": "integer"},
                    "doi": {"type": "string"},
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["citations"],
    "additionalProperties": False,
}

TOPIC_TREND_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "year_from": {"type": "integer"},
        "year_to": {"type": "integer"},
    },
    "required": ["query"],
    "additionalProperties": False,
}

EUROPEPMC_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "year_from": {"type": "integer"},
        "year_to": {"type": "integer"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
    },
    "required": ["query"],
    "additionalProperties": False,
}

SAVE_LIBRARY_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {
            "type": "string",
            "description": "Verified paper ID ('openalex:W...' or 'arxiv:...').",
        },
        "collection": {"type": "string"},
        "method_category": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "reading_status": {
            "type": "string",
            "enum": sorted(ALLOWED_READING_STATUSES),
            "default": ReadingStatus.TO_READ.value,
        },
        "notes": {"type": "string"},
        "fetch_sections": {"type": "boolean", "default": True},
        "research_profile": {
            "type": "string",
            "enum": ["general", "cs_ai", "materials_energy", "biomed", "physics_math"],
        },
    },
    "required": ["paper_id"],
    "additionalProperties": False,
}

LIST_LIBRARY_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "collection": {"type": "string"},
        "method_category": {"type": "string"},
        "reading_status": {"type": "string", "enum": sorted(ALLOWED_READING_STATUSES)},
        "tag": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
    },
    "additionalProperties": False,
}

INGEST_RAG_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {"type": "string"},
    },
    "required": ["paper_id"],
    "additionalProperties": False,
}

QUERY_RAG_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "collection": {"type": "string"},
        "method_category": {"type": "string"},
        "reading_status": {"type": "string", "enum": sorted(ALLOWED_READING_STATUSES)},
        "top_k": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
    },
    "required": ["query"],
    "additionalProperties": False,
}

DOWNLOAD_PDF_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "doi": {
            "type": "string",
            "description": "DOI string or https://doi.org/... URL.",
        },
        "title": {
            "type": "string",
            "description": "Paper title to resolve via CrossRef when DOI is omitted.",
        },
        "paper_id": {
            "type": "string",
            "description": "Optional prefixed paper_id ('arxiv:2406.12045' or 'openalex:W...').",
        },
    },
    "additionalProperties": False,
}

PAPER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {"type": "string"},
        "title": {"type": "string"},
        "authors": {"type": "array", "items": {"type": "string"}},
        "year": {"type": ["integer", "null"]},
        "venue": {"type": ["string", "null"]},
        "doi": {"type": ["string", "null"]},
        "abstract": {"type": ["string", "null"]},
        "url": {"type": ["string", "null"]},
        "citation_count": {"type": ["integer", "null"]},
    },
    "required": [
        "paper_id",
        "title",
        "authors",
        "year",
        "venue",
        "doi",
        "abstract",
        "url",
        "citation_count",
    ],
    "additionalProperties": False,
}

SEARCH_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {"type": "string"},
        "query": {"type": "string"},
        "total": {"type": "integer"},
        "papers": {"type": "array", "items": PAPER_SCHEMA},
    },
    "required": ["source", "query", "total", "papers"],
    "additionalProperties": False,
}

GET_PAPER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {"type": "string"},
        "paper": PAPER_SCHEMA,
        "institutional_access": {"type": "object"},
    },
    "required": ["source", "paper"],
    "additionalProperties": False,
}

CITATION_GRAPH_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {"type": "string"},
        "paper_id": {"type": "string"},
        "relation": {"type": "string"},
        "total": {"type": "integer"},
        "papers": {"type": "array", "items": PAPER_SCHEMA},
    },
    "required": ["source", "paper_id", "relation", "total", "papers"],
    "additionalProperties": False,
}

EXPORT_BIBTEX_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entries_count": {"type": "integer"},
        "bibtex": {"type": "string"},
        "not_found_ids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["entries_count", "bibtex", "not_found_ids"],
    "additionalProperties": False,
}

FETCH_SECTIONS_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {"type": "string"},
        "fulltext_available": {"type": "boolean"},
        "source": {"type": "string"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"heading": {"type": "string"}, "text": {"type": "string"}},
                "required": ["heading", "text"],
                "additionalProperties": False,
            },
        },
        "institutional_access": {"type": "object"},
    },
    "required": ["paper_id", "fulltext_available", "source", "sections"],
    "additionalProperties": False,
}

VERIFY_CITATIONS_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "checked_count": {"type": "integer"},
        "verified_count": {"type": "integer"},
        "mismatch_count": {"type": "integer"},
        "not_found_count": {"type": "integer"},
        "results": {"type": "array", "items": {"type": "object"}},
    },
    "required": [
        "checked_count",
        "verified_count",
        "mismatch_count",
        "not_found_count",
        "results",
    ],
    "additionalProperties": False,
}

TOPIC_TREND_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {"type": "string"},
        "query": {"type": "string"},
        "yearly_counts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"year": {"type": "integer"}, "count": {"type": "integer"}},
                "required": ["year", "count"],
                "additionalProperties": False,
            },
        },
        "representative_papers": {"type": "array", "items": PAPER_SCHEMA},
    },
    "required": ["source", "query", "yearly_counts", "representative_papers"],
    "additionalProperties": False,
}

READ_ONLY = mcp_types.ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
GOVERNED_WRITE = mcp_types.ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

TOOLS: tuple[mcp_types.Tool, ...] = (
    mcp_types.Tool(
        name=SEARCH_PAPERS,
        title="Search papers",
        description=(
            "Search scholarly works on OpenAlex by free-text query, optionally bounded by "
            "publication year. Returns normalized paper records."
        ),
        inputSchema=SEARCH_INPUT_SCHEMA,
        outputSchema=SEARCH_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=GET_PAPER,
        title="Get paper",
        description=(
            "Fetch one scholarly work by its exact prefixed identifier, e.g. "
            "'openalex:W2741809807' or 'arxiv:2406.12045'. Never pass topic keywords "
            "or titles; use search_papers or delegate_research_subtasks for topic "
            "discovery and multi-paper research."
        ),
        inputSchema=GET_PAPER_INPUT_SCHEMA,
        outputSchema=GET_PAPER_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=SEARCH_ARXIV,
        title="Search arXiv",
        description=(
            "Search latest arXiv preprints by query, optional category (e.g. cs.AI, cs.CL), "
            "and sort order (relevance or submittedDate)."
        ),
        inputSchema=SEARCH_ARXIV_INPUT_SCHEMA,
        outputSchema=SEARCH_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=GET_CITATIONS,
        title="Get citations",
        description=(
            "Traverse citation graph forward: list downstream papers citing the given "
            "OpenAlex paper_id, sorted by citation count."
        ),
        inputSchema=CITATION_GRAPH_INPUT_SCHEMA,
        outputSchema=CITATION_GRAPH_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=GET_REFERENCES,
        title="Get references",
        description=(
            "Traverse citation graph backward: list upstream foundational works referenced "
            "by the given OpenAlex paper_id."
        ),
        inputSchema=CITATION_GRAPH_INPUT_SCHEMA,
        outputSchema=CITATION_GRAPH_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=EXPORT_BIBTEX,
        title="Export BibTeX",
        description=(
            "Deterministically export zero-hallucination BibTeX entries from verified "
            "paper IDs ('openalex:W...' or 'arxiv:...')."
        ),
        inputSchema=EXPORT_BIBTEX_INPUT_SCHEMA,
        outputSchema=EXPORT_BIBTEX_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=FETCH_PAPER_SECTIONS,
        title="Fetch paper sections",
        description=(
            "Read full-text sections (e.g. Method, Experiments, Limitations) from arXiv HTML "
            "or Elsevier ScienceDirect institutional API when available."
        ),
        inputSchema=FETCH_SECTIONS_INPUT_SCHEMA,
        outputSchema=FETCH_SECTIONS_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=VERIFY_CITATIONS,
        title="Verify citations",
        description=(
            "Fact-check a list of claimed citations (title, authors, year, DOI) against "
            "real scholarly records, returning VERIFIED, PARTIAL_MISMATCH, or NOT_FOUND."
        ),
        inputSchema=VERIFY_CITATIONS_INPUT_SCHEMA,
        outputSchema=VERIFY_CITATIONS_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=GET_TOPIC_TREND,
        title="Get topic trend",
        description=(
            "Aggregate yearly publication counts and top representative papers for a "
            "research topic across years."
        ),
        inputSchema=TOPIC_TREND_INPUT_SCHEMA,
        outputSchema=TOPIC_TREND_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=SEARCH_EUROPEPMC,
        title="Search Europe PMC",
        description=(
            "Search biomedical and life-sciences literature via Europe PMC (returns PMID/PMCID, "
            "DOI, journal, year, and abstract)."
        ),
        inputSchema=EUROPEPMC_INPUT_SCHEMA,
        outputSchema=SEARCH_OUTPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=SAVE_PAPER_TO_LIBRARY,
        title="Save paper to library",
        description=(
            "Save and auto-classify a verified paper into the workspace Zotero-style literature "
            "library with collection, method category, tags, reading_status, notes, and optional "
            "full-text sections. WRITE tool governed by approval policy."
        ),
        inputSchema=SAVE_LIBRARY_INPUT_SCHEMA,
        annotations=GOVERNED_WRITE,
    ),
    mcp_types.Tool(
        name=LIST_LIBRARY_PAPERS,
        title="List library papers",
        description=(
            "List and filter saved papers in the workspace literature library by collection, "
            "method_category, reading_status, or tag."
        ),
        inputSchema=LIST_LIBRARY_INPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=INGEST_PAPER_TO_RAG,
        title="Ingest paper to RAG",
        description=(
            "Slice a saved paper (metadata, abstract, researcher notes, and full-text sections) "
            "into section-grounded RAG chunks with [paper_id | Section] locators for cross-paper "
            "PaperQA2-style retrieval. WRITE tool governed by approval policy."
        ),
        inputSchema=INGEST_RAG_INPUT_SCHEMA,
        annotations=GOVERNED_WRITE,
    ),
    mcp_types.Tool(
        name=QUERY_LIBRARY_RAG,
        title="Query library RAG",
        description=(
            "Search across RAG-indexed papers in the workspace library and return ranked "
            "section-level evidence snippets with exact [paper_id | Section] citations."
        ),
        inputSchema=QUERY_RAG_INPUT_SCHEMA,
        annotations=READ_ONLY,
    ),
    mcp_types.Tool(
        name=DOWNLOAD_PAPER_PDF,
        title="Download paper PDF",
        description=(
            "Resolve a paper by DOI, title, or paper_id and download its PDF into the local "
            "workspace papers directory via Open Access or institutional campus/VPN subscription. "
            "WRITE tool governed by approval policy."
        ),
        inputSchema=DOWNLOAD_PDF_INPUT_SCHEMA,
        annotations=GOVERNED_WRITE,
    ),
    mcp_types.Tool(
        name=LIST_RESEARCH_PROFILES,
        title="List research profiles",
        description=(
            "List supported discipline research source profiles (cs_ai, materials_energy, biomed, "
            "physics_math, general) with preferred journals and source priorities."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=READ_ONLY,
    ),
)


def build_server(
    client: Any,
    *,
    external_sources: ExternalScholarlySources | None = None,
    library_store: LiteratureLibraryStore | None = None,
) -> Server[Any]:
    """Wire all 14 READ/WRITE literature tools onto a low-level MCP server."""

    sources = external_sources or (
        client
        if hasattr(client, "search_arxiv")
        else ExternalScholarlySources(
            institutional=getattr(client, "institutional", None)
            or InstitutionalAccessConfig.from_env()
        )
    )
    inst_cfg: InstitutionalAccessConfig = getattr(
        sources, "institutional", InstitutionalAccessConfig.from_env()
    )
    library = library_store or LiteratureLibraryStore(
        os.environ.get("LITERATURE_MCP_LIBRARY_DB", ":memory:")
    )

    async def on_list_tools(
        _ctx: ServerRequestContext[Any], _params: mcp_types.PaginatedRequestParams | None
    ) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(tools=list(TOOLS), nextCursor=None)

    async def on_call_tool(
        _ctx: ServerRequestContext[Any], params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        arguments = dict(params.arguments or {})
        try:
            if params.name == SEARCH_PAPERS:
                _reject_unknown(arguments, SEARCH_INPUT_SCHEMA)
                payload = await _search(client, sources, arguments)
            elif params.name == GET_PAPER:
                _reject_unknown(arguments, GET_PAPER_INPUT_SCHEMA)
                payload = await _get_paper(client, sources, inst_cfg, arguments)
            elif params.name == SEARCH_ARXIV:
                _reject_unknown(arguments, SEARCH_ARXIV_INPUT_SCHEMA)
                payload = await _search_arxiv(sources, arguments)
            elif params.name == GET_CITATIONS:
                _reject_unknown(arguments, CITATION_GRAPH_INPUT_SCHEMA)
                payload = await _get_citations(client, arguments)
            elif params.name == GET_REFERENCES:
                _reject_unknown(arguments, CITATION_GRAPH_INPUT_SCHEMA)
                payload = await _get_references(client, arguments)
            elif params.name == EXPORT_BIBTEX:
                _reject_unknown(arguments, EXPORT_BIBTEX_INPUT_SCHEMA)
                payload = await _export_bibtex(client, sources, arguments)
            elif params.name == FETCH_PAPER_SECTIONS:
                _reject_unknown(arguments, FETCH_SECTIONS_INPUT_SCHEMA)
                payload = await _fetch_sections(client, sources, inst_cfg, arguments)
            elif params.name == VERIFY_CITATIONS:
                _reject_unknown(arguments, VERIFY_CITATIONS_INPUT_SCHEMA)
                payload = await _verify_citations(client, sources, arguments)
            elif params.name == GET_TOPIC_TREND:
                _reject_unknown(arguments, TOPIC_TREND_INPUT_SCHEMA)
                payload = await _get_topic_trend(client, arguments)
            elif params.name == SEARCH_EUROPEPMC:
                _reject_unknown(arguments, EUROPEPMC_INPUT_SCHEMA)
                payload = await _search_europepmc(sources, arguments)
            elif params.name == SAVE_PAPER_TO_LIBRARY:
                _reject_unknown(arguments, SAVE_LIBRARY_INPUT_SCHEMA)
                operation_id = _SAVE_OPERATION_ID.get()
                if operation_id is None:
                    operation_id = uuid4().hex
                if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", operation_id):
                    raise OpenAlexError("Invalid save operation ID.")
                try:
                    payload = await _save_to_library(
                        client, sources, inst_cfg, library, arguments, operation_id
                    )
                except SaveOutcomeUnknown:
                    return mcp_types.CallToolResult(
                        content=[mcp_types.TextContent(text="Save outcome unknown.")],
                        structuredContent={
                            "dispatch_state": "UNKNOWN_OUTCOME",
                            "operation_id": operation_id,
                        },
                        isError=True,
                    )
            elif params.name == LIST_LIBRARY_PAPERS:
                _reject_unknown(arguments, LIST_LIBRARY_INPUT_SCHEMA)
                payload = _list_library(library, arguments)
            elif params.name == INGEST_PAPER_TO_RAG:
                _reject_unknown(arguments, INGEST_RAG_INPUT_SCHEMA)
                payload = _ingest_to_rag(library, arguments)
            elif params.name == QUERY_LIBRARY_RAG:
                _reject_unknown(arguments, QUERY_RAG_INPUT_SCHEMA)
                payload = _query_library_rag(library, arguments)
            elif params.name == DOWNLOAD_PAPER_PDF:
                _reject_unknown(arguments, DOWNLOAD_PDF_INPUT_SCHEMA)
                payload = await _download_pdf(client, sources, arguments)
            elif params.name == LIST_RESEARCH_PROFILES:
                _reject_unknown(arguments, {"properties": {}})
                payload = {"profiles": list_research_profiles()}
            else:
                return _tool_error(f"Unknown tool: {params.name}")
        except OpenAlexError as exc:
            logger.info("literature.tool name=%s status=error", params.name)
            return _tool_error(str(exc))
        except Exception:  # noqa: BLE001 - the server must outlive any one call
            logger.exception("literature.tool name=%s status=unexpected", params.name)
            return _tool_error("The literature server failed to complete this call.")
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(text=_summary(params.name, payload))],
            structuredContent=payload,
            isError=False,
        )

    return Server(
        SERVER_NAME,
        version=SERVER_VERSION,
        title="Literature MCP Server",
        instructions=(
            "Read-only multi-source literature server (OpenAlex, arXiv, Europe PMC, "
            "citation graph, section reader, citation verification, BibTeX, trends). "
            "Report failures and empty results verbatim; never invent papers."
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def _reject_unknown(arguments: dict[str, Any], schema: dict[str, Any]) -> None:
    unknown = sorted(set(arguments) - set(schema.get("properties") or {}))
    if unknown:
        raise OpenAlexError(f"Unknown argument(s): {', '.join(unknown)}.")


async def _ordered_search(
    client: Any,
    sources: Any,
    query: str,
    limit: int,
    profile_key: str,
) -> dict[str, Any]:
    """Gather from sources in the discipline's priority order (multi-source).

    Only sources with a wired resolver participate (arXiv, Europe PMC, OpenAlex);
    venue-only priorities are skipped. Results are tagged with the source that
    produced them so the response is auditable against the profile order.
    """
    order = resolve_source_order(profile_key)
    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    searched: list[str] = []
    for source in order:
        if len(collected) >= limit:
            break
        remaining = limit - len(collected)
        papers: list[dict[str, Any]] = []
        try:
            if source == "arxiv":
                papers = await sources.search_arxiv(query, limit=remaining)
                searched.append("arxiv")
            elif source == "europepmc":
                _total, papers = await sources.search_europepmc(query, limit=remaining)
                searched.append("europepmc")
            elif source in ("openalex", "crossref"):
                raw = await client.search_works(query, limit=remaining)
                papers = normalize_search_result(raw, query=query, limit=remaining)["papers"]
                searched.append(source)
            else:
                continue
        except Exception:  # noqa: BLE001 - one source failing must not sink the search
            continue
        for paper in papers:
            if not isinstance(paper, dict):
                continue
            pid = paper.get("paper_id")
            if isinstance(pid, str):
                if pid in seen:
                    continue
                seen.add(pid)
            collected.append({**paper, "source": source})
            if len(collected) >= limit:
                break
    return {
        "source": profile_key,
        "query": query,
        "total": len(collected),
        "papers": collected,
        "research_profile": profile_key,
        "source_order": list(order),
        "sources_searched": searched,
    }


async def _search(client: Any, sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpenAlexError("query is required and must be a non-empty string.")
    limit = clamp_limit(_optional_int(arguments.get("limit"), "limit"))
    profile_key = get_research_profile(
        arguments.get("research_profile") or _trusted_research_profile()
    ).key
    # A discipline (other than general) with wired sources drives real multi-source
    # ordering; general keeps the single OpenAlex call.
    if sources is not None and profile_key != "general":
        return await _ordered_search(client, sources, query.strip(), limit, profile_key)
    payload = await client.search_works(
        query,
        year_from=_optional_int(arguments.get("year_from"), "year_from"),
        year_to=_optional_int(arguments.get("year_to"), "year_to"),
        limit=limit,
    )
    result = normalize_search_result(payload, query=query.strip(), limit=limit)
    result["research_profile"] = profile_key
    result["source_order"] = list(resolve_source_order(profile_key))
    return result


async def _resolve_any_paper(client: Any, sources: Any, paper_id: str) -> dict[str, Any]:
    if paper_id.strip().lower().startswith("arxiv:"):
        return await sources.get_arxiv_paper(paper_id)
    work = await client.get_work(parse_paper_id(paper_id))
    record = normalize_paper(work)
    if record is None:
        raise OpenAlexError("No usable paper record exists for that id.")
    return record


async def _get_paper(
    client: Any,
    sources: Any,
    inst_cfg: InstitutionalAccessConfig,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise OpenAlexError("paper_id is required and must be a string.")
    record = await _resolve_any_paper(client, sources, paper_id)
    source = "arxiv" if record["paper_id"].startswith("arxiv:") else SOURCE
    return {
        "source": source,
        "paper": record,
        "institutional_access": build_institutional_access_hint(
            doi=record.get("doi"),
            url=record.get("url"),
            config=inst_cfg,
        ),
    }


async def _search_arxiv(sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpenAlexError("query is required and must be a non-empty string.")
    limit = _optional_int(arguments.get("limit"), "limit") or 10
    category = arguments.get("category")
    sort_by = str(arguments.get("sort_by") or "relevance")
    papers = await sources.search_arxiv(
        query.strip(),
        category=str(category).strip() if isinstance(category, str) and category.strip() else None,
        sort_by=sort_by,
        limit=limit,
    )
    return {
        "source": "arxiv",
        "query": query.strip(),
        "total": len(papers),
        "papers": papers,
    }


async def _get_citations(client: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str):
        raise OpenAlexError("paper_id is required and must be a string.")
    work_id = parse_paper_id(paper_id)
    limit = _optional_int(arguments.get("limit"), "limit") or 10
    raw = await client.get_citations(work_id, limit=limit)
    norm = normalize_search_result(raw, query=f"cites:{work_id}", limit=limit)
    return {
        "source": SOURCE,
        "paper_id": f"{SOURCE}:{work_id}",
        "relation": "cited_by",
        "total": norm["total"],
        "papers": norm["papers"],
    }


async def _get_references(client: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str):
        raise OpenAlexError("paper_id is required and must be a string.")
    work_id = parse_paper_id(paper_id)
    limit = _optional_int(arguments.get("limit"), "limit") or 10
    work = await client.get_work(work_id)
    ref_uris = [str(u) for u in (work.get("referenced_works") or []) if isinstance(u, str)]
    ref_ids = [uri.rsplit("/", 1)[-1] for uri in ref_uris][:limit]
    raw = await client.get_works_by_ids(ref_ids, limit=limit)
    norm = normalize_search_result(raw, query=f"references:{work_id}", limit=limit)
    return {
        "source": SOURCE,
        "paper_id": f"{SOURCE}:{work_id}",
        "relation": "references",
        "total": len(ref_uris),
        "papers": norm["papers"],
    }


async def _export_bibtex(client: Any, sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    raw_ids = arguments.get("paper_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise OpenAlexError("paper_ids must be a non-empty list of strings.")
    entries: list[str] = []
    not_found: list[str] = []
    for pid in raw_ids[:20]:
        if not isinstance(pid, str) or not pid.strip():
            continue
        try:
            paper = await _resolve_any_paper(client, sources, pid.strip())
            entries.append(format_bibtex(paper))
        except OpenAlexError:
            not_found.append(pid.strip())
    return {
        "entries_count": len(entries),
        "bibtex": "\n\n".join(entries),
        "not_found_ids": not_found,
    }


async def _fetch_sections(
    client: Any,
    sources: Any,
    inst_cfg: InstitutionalAccessConfig,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise OpenAlexError("paper_id is required and must be a string.")
    req_secs = arguments.get("sections")
    requested = [str(s) for s in req_secs] if isinstance(req_secs, list) else None
    pid = paper_id.strip()

    if pid.lower().startswith("arxiv:"):
        res = await sources.fetch_arxiv_sections(pid, requested_sections=requested)
        return {
            "paper_id": res["paper_id"],
            "fulltext_available": bool(res["fulltext_available"]),
            "source": "arxiv_html",
            "sections": list(res["sections"]),
            "institutional_access": build_institutional_access_hint(
                doi=None,
                url=f"https://arxiv.org/abs/{parse_arxiv_id(pid)}",
                config=inst_cfg,
            ),
        }

    # OpenAlex paper -> try linked arXiv DOI first, then Elsevier institutional API
    record = await _resolve_any_paper(client, sources, pid)
    doi = record.get("doi") or ""
    if "arxiv." in doi.lower():
        arxiv_id = doi.lower().split("arxiv.", 1)[-1]
        res = await sources.fetch_arxiv_sections(f"arxiv:{arxiv_id}", requested_sections=requested)
        if res.get("fulltext_available"):
            return {
                "paper_id": record["paper_id"],
                "fulltext_available": True,
                "source": "arxiv_html",
                "sections": list(res["sections"]),
                "institutional_access": build_institutional_access_hint(
                    doi=record.get("doi"), url=record.get("url"), config=inst_cfg
                ),
            }

    if doi and hasattr(sources, "fetch_elsevier_fulltext"):
        els = await sources.fetch_elsevier_fulltext(doi, requested_sections=requested)
        if els.get("fulltext_available"):
            return {
                "paper_id": record["paper_id"],
                "fulltext_available": True,
                "source": "elsevier_institutional",
                "sections": list(els["sections"]),
                "institutional_access": build_institutional_access_hint(
                    doi=record.get("doi"), url=record.get("url"), config=inst_cfg
                ),
            }

    return {
        "paper_id": record["paper_id"],
        "fulltext_available": False,
        "source": "abstract_only",
        "sections": (
            [{"heading": "Abstract", "text": record["abstract"]}]
            if record.get("abstract")
            else []
        ),
        "institutional_access": build_institutional_access_hint(
            doi=record.get("doi"), url=record.get("url"), config=inst_cfg
        ),
    }


async def _verify_citations(client: Any, sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    citations = arguments.get("citations")
    if not isinstance(citations, list) or not citations:
        raise OpenAlexError("citations must be a non-empty list.")
    results: list[dict[str, Any]] = []
    for item in citations[:15]:
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            continue
        title = str(item["title"]).strip()
        candidates: list[dict[str, Any]] = []
        try:
            oa_raw = await client.search_works(title, limit=5)
            candidates.extend(normalize_search_result(oa_raw, query=title, limit=5)["papers"])
        except OpenAlexError:
            pass
        if not candidates:
            try:
                candidates.extend(await sources.search_arxiv(title, limit=3))
            except OpenAlexError:
                pass
        results.append(verify_single_citation(item, candidates))

    return {
        "checked_count": len(results),
        "verified_count": sum(1 for r in results if r["status"] == "VERIFIED"),
        "mismatch_count": sum(1 for r in results if r["status"] == "PARTIAL_MISMATCH"),
        "not_found_count": sum(1 for r in results if r["status"] == "NOT_FOUND"),
        "results": results,
    }


async def _get_topic_trend(client: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpenAlexError("query is required and must be a non-empty string.")
    year_from = _optional_int(arguments.get("year_from"), "year_from")
    year_to = _optional_int(arguments.get("year_to"), "year_to")
    trend_raw = await client.get_topic_trend(
        query.strip(), year_from=year_from, year_to=year_to
    )
    yearly: list[dict[str, int]] = []
    for bucket in trend_raw.get("group_by") or []:
        key = str(bucket.get("key") or "")
        cnt = bucket.get("count")
        if key.isdigit() and isinstance(cnt, int):
            yearly.append({"year": int(key), "count": cnt})
    yearly.sort(key=lambda b: b["year"])

    top_raw = await client.search_works(
        query.strip(), year_from=year_from, year_to=year_to, limit=5
    )
    rep_papers = normalize_search_result(top_raw, query=query.strip(), limit=5)["papers"]
    return {
        "source": SOURCE,
        "query": query.strip(),
        "yearly_counts": yearly,
        "representative_papers": rep_papers,
    }


async def _search_europepmc(sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpenAlexError("query is required and must be a non-empty string.")
    limit = _optional_int(arguments.get("limit"), "limit") or 10
    total, papers = await sources.search_europepmc(
        query.strip(),
        year_from=_optional_int(arguments.get("year_from"), "year_from"),
        year_to=_optional_int(arguments.get("year_to"), "year_to"),
        limit=limit,
    )
    return {
        "source": "europepmc",
        "query": query.strip(),
        "total": total,
        "papers": papers,
    }


_SAVE_OPERATION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "literature_save_operation_id", default=None
)
WORKSPACE_CONTEXT_HEADER = "x-agenthub-workspace-id"
WORKSPACE_CONTEXT_SIGNATURE_HEADER = "x-agenthub-context-signature"
_TRUSTED_WORKSPACE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "literature_mcp_trusted_workspace_id", default=None
)
RESEARCH_PROFILE_HEADER = "x-agenthub-research-profile"
_TRUSTED_RESEARCH_PROFILE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "literature_mcp_trusted_research_profile", default=None
)


def _trusted_research_profile() -> str | None:
    return _TRUSTED_RESEARCH_PROFILE.get()


@contextlib.contextmanager
def bind_research_profile(profile_key: str | None):
    """Bind the caller's whitelisted discipline profile for this request."""
    cleaned = (
        profile_key.strip().lower()
        if isinstance(profile_key, str) and profile_key.strip()
        else None
    )
    if cleaned not in RESEARCH_SOURCE_PROFILES:
        cleaned = None
    token = _TRUSTED_RESEARCH_PROFILE.set(cleaned)
    try:
        yield
    finally:
        _TRUSTED_RESEARCH_PROFILE.reset(token)


def sign_workspace_context(
    workspace_id: str,
    secret: str,
    *,
    audience: str = SERVER_NAME,
) -> str:
    """Compute audience-bound HMAC-SHA256 caller signature for a workspace header."""
    payload = f"{audience.strip()}:{workspace_id.strip()}".encode()
    return hmac.new(
        secret.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()


@contextlib.contextmanager
def bind_trusted_workspace(workspace_id: str | None) -> Iterator[None]:
    """Bind the authenticated workspace_id for the duration of a request or test."""
    cleaned = (
        workspace_id.strip()
        if isinstance(workspace_id, str) and workspace_id.strip()
        else None
    )
    token = _TRUSTED_WORKSPACE_ID.set(cleaned)
    try:
        yield
    finally:
        _TRUSTED_WORKSPACE_ID.reset(token)


def _resolve_trusted_workspace(arguments: dict[str, Any]) -> str:
    """Resolve tenant workspace exclusively from trusted execution context (fail-closed)."""
    trusted = _TRUSTED_WORKSPACE_ID.get()
    if not trusted or trusted.lower() == "default":
        raise OpenAlexError(
            "Trusted workspace context (X-AgentHub-Workspace-Id) "
            "is required for library operations."
        )
    supplied = arguments.get("workspace_id")
    if supplied is not None:
        supplied_clean = str(supplied).strip()
        if supplied_clean and supplied_clean != trusted:
            raise OpenAlexError(
                "workspace_id argument does not match the authenticated workspace context."
            )
    return trusted


async def _save_to_library(
    client: Any,
    sources: Any,
    inst_cfg: InstitutionalAccessConfig,
    library: LiteratureLibraryStore,
    arguments: dict[str, Any],
    operation_id: str | None = None,
) -> dict[str, Any]:
    operation_id = operation_id or uuid4().hex
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise OpenAlexError("paper_id is required and must be a string.")
    ws = _resolve_trusted_workspace(arguments)
    request_hash = hashlib.sha256(
        json.dumps([arguments, _trusted_research_profile()], sort_keys=True).encode()
    ).hexdigest()
    key = dict(workspace_id=ws, operation_id=operation_id, request_hash=request_hash)
    try:
        previous = library.get_save_receipt(**key)
    except SaveRejected as exc:
        raise OpenAlexError(str(exc)) from None
    except Exception as exc:
        raise SaveOutcomeUnknown from exc
    if previous is not None:
        return {"status": "SAVED", "paper": previous.to_dict(), "operation_id": operation_id}
    record = await _resolve_any_paper(client, sources, paper_id.strip())
    sections: list[dict[str, str]] = []
    if arguments.get("fetch_sections", True):
        sec_res = await _fetch_sections(
            client, sources, inst_cfg, {"paper_id": record["paper_id"]}
        )
        sections = list(sec_res.get("sections") or [])
    try:
        saved = library.save_paper(
            **key,
            paper=record,
            collection=arguments.get("collection"),
            method_category=arguments.get("method_category"),
            tags=arguments.get("tags"),
            reading_status=str(arguments.get("reading_status") or ReadingStatus.TO_READ.value),
            notes=str(arguments.get("notes") or ""),
            sections=sections,
            research_profile=arguments.get("research_profile"),
        )
    except SaveRejected as exc:
        raise OpenAlexError(str(exc)) from None
    except Exception as exc:
        raise SaveOutcomeUnknown from exc
    try:
        return {"status": "SAVED", "paper": saved.to_dict(), "operation_id": operation_id}
    except Exception as exc:
        raise SaveOutcomeUnknown from exc


def _list_library(library: LiteratureLibraryStore, arguments: dict[str, Any]) -> dict[str, Any]:
    ws = _resolve_trusted_workspace(arguments)
    limit = _optional_int(arguments.get("limit"), "limit") or 25
    items = library.list_papers(
        workspace_id=ws,
        collection=arguments.get("collection"),
        method_category=arguments.get("method_category"),
        reading_status=arguments.get("reading_status"),
        tag=arguments.get("tag"),
        limit=limit,
    )
    return {
        "workspace_id": ws,
        "total": len(items),
        "papers": [i.to_dict() for i in items],
    }


def _ingest_to_rag(library: LiteratureLibraryStore, arguments: dict[str, Any]) -> dict[str, Any]:
    paper_id = arguments.get("paper_id")
    if not isinstance(paper_id, str) or not paper_id.strip():
        raise OpenAlexError("paper_id is required and must be a string.")
    ws = _resolve_trusted_workspace(arguments)
    try:
        res = library.index_paper_chunks(workspace_id=ws, paper_id=paper_id.strip())
    except ValueError as exc:
        raise OpenAlexError(str(exc)) from None
    return {"status": "INDEXED", "workspace_id": ws, **res}


def _query_library_rag(
    library: LiteratureLibraryStore, arguments: dict[str, Any]
) -> dict[str, Any]:
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpenAlexError("query is required and must be a non-empty string.")
    ws = _resolve_trusted_workspace(arguments)
    top_k = _optional_int(arguments.get("top_k"), "top_k") or 5
    hits = library.query_rag(
        workspace_id=ws,
        query=query.strip(),
        collection=arguments.get("collection"),
        method_category=arguments.get("method_category"),
        reading_status=arguments.get("reading_status"),
        top_k=top_k,
    )
    return {
        "workspace_id": ws,
        "query": query.strip(),
        "total_hits": len(hits),
        "evidence": hits,
    }


_DOWNLOAD_LINK_SOURCE_HINTS: tuple[tuple[str, str], ...] = (
    ("openreview", "openreview"),
    ("acl anthology", "acl_anthology"),
    ("chemrxiv", "chemrxiv"),
    ("biorxiv", "biorxiv"),
    ("medrxiv", "medrxiv"),
    ("nature", "nature"),
    ("springer", "springer"),
    ("ieee", "ieee"),
    ("acs", "acs"),
    ("wiley", "wiley"),
    ("rsc", "rsc"),
    ("science", "science"),
    ("open access", "unpaywall"),
)


def _download_link_source_key(label: str) -> str | None:
    low = (label or "").lower()
    for needle, key in _DOWNLOAD_LINK_SOURCE_HINTS:
        if needle in low:
            return key
    return None


def _order_one_click_links(
    links: list[dict[str, Any]], profile_key: str
) -> list[dict[str, Any]]:
    """Stable-sort one-click download links by the discipline's download order."""
    order = resolve_download_order(profile_key)
    rank = {source: index for index, source in enumerate(order)}
    big = len(order) + 10
    return sorted(
        links,
        key=lambda link: rank.get(
            _download_link_source_key(str(link.get("label", ""))) or "", big
        ),
    )


async def _download_pdf(client: Any, sources: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    doi = arguments.get("doi")
    title = arguments.get("title")
    paper_id = arguments.get("paper_id")
    if not any(isinstance(v, str) and v.strip() for v in (doi, title, paper_id)):
        raise OpenAlexError("At least one of doi, title, or paper_id is required.")
    if (
        isinstance(paper_id, str)
        and paper_id.strip().lower().startswith("openalex:")
        and not doi
    ):
        rec = await _resolve_any_paper(client, sources, paper_id.strip())
        doi = rec.get("doi")
        title = title or rec.get("title")
    result = await sources.download_paper_pdf(
        doi=doi.strip() if isinstance(doi, str) and doi.strip() else None,
        title=title.strip() if isinstance(title, str) and title.strip() else None,
        paper_id=paper_id.strip() if isinstance(paper_id, str) and paper_id.strip() else None,
    )
    profile_key = get_research_profile(
        arguments.get("research_profile") or _trusted_research_profile()
    ).key
    if isinstance(result, dict):
        links = result.get("one_click_links")
        if isinstance(links, list) and links:
            result["one_click_links"] = _order_one_click_links(links, profile_key)
        result["research_profile"] = profile_key
    return result


def _optional_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise OpenAlexError(f"{field} must be an integer.")
    return value


def _summary(tool_name: str, payload: dict[str, Any]) -> str:
    if tool_name in (SEARCH_PAPERS, SEARCH_ARXIV, SEARCH_EUROPEPMC):
        return (
            f"{len(payload['papers'])} paper(s) returned for {payload['query']!r} "
            f"out of {payload['total']} match(es) on {payload['source']}."
        )
    if tool_name == GET_PAPER:
        return f"Paper {payload['paper']['paper_id']} returned from {payload['source']}."
    if tool_name in (GET_CITATIONS, GET_REFERENCES):
        return (
            f"{len(payload['papers'])} {payload['relation']} paper(s) returned for "
            f"{payload['paper_id']} (total {payload['total']})."
        )
    if tool_name == EXPORT_BIBTEX:
        return f"Exported {payload['entries_count']} BibTeX entry(ies)."
    if tool_name == FETCH_PAPER_SECTIONS:
        return (
            f"Fetched {len(payload['sections'])} section(s) for {payload['paper_id']} "
            f"(fulltext_available={payload['fulltext_available']})."
        )
    if tool_name == VERIFY_CITATIONS:
        return (
            f"Verified {payload['verified_count']}/{payload['checked_count']} citations "
            f"(mismatch={payload['mismatch_count']}, not_found={payload['not_found_count']})."
        )
    if tool_name == GET_TOPIC_TREND:
        return (
            f"Trend across {len(payload['yearly_counts'])} year(s) for {payload['query']!r} "
            f"with {len(payload['representative_papers'])} representative paper(s)."
        )
    if tool_name == SAVE_PAPER_TO_LIBRARY:
        p = payload["paper"]
        return (
            f"Saved {p['paper_id']} into collection={p['collection']!r} "
            f"(method={p['method_category']!r}, status={p['reading_status']!r})."
        )
    if tool_name == LIST_LIBRARY_PAPERS:
        return f"Returned {payload['total']} paper(s) from workspace library."
    if tool_name == INGEST_PAPER_TO_RAG:
        return (
            f"Indexed {payload['chunks_indexed']} RAG section chunk(s) for {payload['paper_id']}."
        )
    if tool_name == QUERY_LIBRARY_RAG:
        return (
            f"Retrieved {payload['total_hits']} grounded section snippet(s) for "
            f"{payload['query']!r}."
        )
    if tool_name == DOWNLOAD_PAPER_PDF:
        if payload.get("status") == "DOWNLOADED":
            return (
                f"Downloaded PDF ({payload['size_bytes']} bytes) to {payload['saved_path']}."
            )
        return f"PDF requires institutional/manual access for DOI={payload.get('doi')!r}."
    return "Literature tool completed."


def _tool_error(message: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(content=[mcp_types.TextContent(text=message)], isError=True)


class _TrustedWorkspaceMiddleware:
    """ASGI middleware authenticating X-AgentHub-Workspace-Id via HMAC-SHA256."""

    def __init__(self, app: Any, *, context_secret: str | None = None) -> None:
        self._app = app
        self._context_secret = (context_secret or "").strip()

    def _effective_secret(self) -> str:
        return (
            self._context_secret
            or os.environ.get("LITERATURE_MCP_CONTEXT_SECRET", "").strip()
            or os.environ.get("AGENTHUB_MCP_CONTEXT_SECRET", "").strip()
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        raw_ws: str | None = None
        raw_sig: str | None = None
        operation_id = None
        raw_profile: str | None = None
        for raw_name, raw_value in scope.get("headers") or ():
            name = raw_name.decode("latin-1").lower()
            if name == WORKSPACE_CONTEXT_HEADER:
                raw_ws = raw_value.decode("latin-1").strip() or None
            elif name == WORKSPACE_CONTEXT_SIGNATURE_HEADER:
                raw_sig = raw_value.decode("latin-1").strip() or None
            elif name == "x-agenthub-idempotency-key":
                operation_id = raw_value.decode("latin-1") if operation_id is None else ""
            elif name == RESEARCH_PROFILE_HEADER:
                raw_profile = raw_value.decode("latin-1").strip() or None

        secret = self._effective_secret()
        verified_ws: str | None = None
        if raw_ws and secret and raw_sig:
            expected = sign_workspace_context(raw_ws, secret)
            if hmac.compare_digest(raw_sig.lower(), expected.lower()):
                verified_ws = raw_ws
        # The profile header is only honoured inside an authenticated workspace
        # channel; outside it, it is ignored (never trusted from an open caller).
        profile = raw_profile if verified_ws else None
        with bind_trusted_workspace(verified_ws):
            with bind_research_profile(profile):
                token = _SAVE_OPERATION_ID.set(operation_id if verified_ws else None)
                try:
                    await self._app(scope, receive, send)
                finally:
                    _SAVE_OPERATION_ID.reset(token)


def create_app(
    *,
    host: str | None = None,
    mailto: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    path: str | None = None,
    client: Any | None = None,
    library_store: LiteratureLibraryStore | None = None,
    context_secret: str | None = None,
) -> Any:
    """Build the Starlette app serving this server over Streamable HTTP."""

    active_client = (
        client
        if client is not None
        else OpenAlexClient(
            mailto=mailto if mailto is not None else _env_mailto(),
            api_key=api_key if api_key is not None else _env_api_key(),
            base_url=base_url or _env_base_url(),
        )
    )
    inner = build_server(active_client, library_store=library_store).streamable_http_app(
        streamable_http_path=path or DEFAULT_PATH,
        host=host or _env_host(),
    )
    return _TrustedWorkspaceMiddleware(inner, context_secret=context_secret)


def _env_host() -> str:
    return os.environ.get("LITERATURE_MCP_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST


def _env_port() -> int:
    raw = os.environ.get("LITERATURE_MCP_PORT", "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"LITERATURE_MCP_PORT is not a port number: {raw!r}") from None


def _env_mailto() -> str:
    return os.environ.get("LITERATURE_MCP_MAILTO", DEFAULT_MAILTO).strip()


def _env_api_key() -> str:
    return os.environ.get("LITERATURE_MCP_API_KEY", "").strip()


def _env_base_url() -> str:
    return os.environ.get("LITERATURE_MCP_BASE_URL", "").strip() or OPENALEX_BASE_URL


def main() -> None:
    """Run the server over Streamable HTTP until interrupted."""

    import uvicorn
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host = _env_host()
    port = _env_port()
    mailto = _env_mailto()
    api_key = _env_api_key()
    if api_key:
        logging.getLogger("httpx2").setLevel(logging.WARNING)
    base_url = _env_base_url()
    app = create_app(
        host=host, mailto=mailto, api_key=api_key, base_url=base_url, path=DEFAULT_PATH
    )
    logger.info("literature.serve host=%s port=%s path=%s", host, port, DEFAULT_PATH)
    uvicorn.run(app, host=host, port=port, log_level="info")


__all__ = [
    "EXPORT_BIBTEX",
    "FETCH_PAPER_SECTIONS",
    "GET_CITATIONS",
    "GET_PAPER",
    "GET_PAPER_INPUT_SCHEMA",
    "GET_PAPER_OUTPUT_SCHEMA",
    "GET_REFERENCES",
    "GET_TOPIC_TREND",
    "PAPER_SCHEMA",
    "SEARCH_ARXIV",
    "SEARCH_EUROPEPMC",
    "SEARCH_INPUT_SCHEMA",
    "SEARCH_OUTPUT_SCHEMA",
    "SEARCH_PAPERS",
    "SERVER_NAME",
    "SERVER_VERSION",
    "TOOLS",
    "VERIFY_CITATIONS",
    "build_server",
    "create_app",
    "main",
]
