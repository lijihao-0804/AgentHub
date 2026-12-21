"""K1: parser coordinates must survive compact ranking and private citation replay."""

import json
from dataclasses import replace
from uuid import UUID

import pytest

from benchmarks.public_rag.consumer_replay import (
    CONTEXT,
    SNAPSHOT,
    CachedConsumerRetriever,
    _Session,
    definition,
)
from packages.agent_runtime.evidence_registry import visible_evidence_registry
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.chunking import build_deterministic_chunks
from packages.knowledge.evidence_plan import assemble_evidence_plan, model_evidence_locator
from packages.knowledge.evidence_set import selection_messages
from packages.knowledge.parser import _parse_content
from packages.model_gateway.contracts import ModelMessage
from packages.tools.builtins.search_knowledge import search_knowledge
from packages.tools.contracts import ToolExecutionContext
from packages.tools.errors import ToolHandlerError
from tests.unit.test_rag06_parsing import office_result, package, presentation


def _chunk(parsed, revision):
    return build_deterministic_chunks(
        UUID(int=revision), parsed, chunk_size_chars=100, chunk_overlap_chars=0
    )[-1]


def _txt():
    return _chunk(
        _parse_content(b"First source", "text/plain", max_pdf_pages=1, max_parsed_chars=256), 5000
    )


def _reader(chunks):
    rows = [
        dict(
            document_id=str(i),
            chunk_id=c.chunk_id,
            body=c.text,
            start=0,
            end=len(c.text),
            rerank_score=2 - i,
            title=f"Source {i}",
        )
        for i, c in enumerate(chunks)
    ]
    reader = CachedConsumerRetriever(rows, rows)
    for c in chunks:
        reader.records[c.chunk_id][0].locator = {**c.locator, "private": "PRIVATE_MARKER"}
    return reader


async def _search(reader):
    tool = definition()
    config = {
        **tool.retrieval_config,
        "final_top_k": 1,
        "context_budget_bytes": 8192,
        "evidence_projection": "compact_v1",
    }
    return await search_knowledge(
        ToolExecutionContext(CONTEXT, UUID(int=9), "call"),
        replace(tool, retrieval_config=config),
        {"query": "source", "limit": 1},
        _Session,
        retriever=reader,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "content", "position"),
    [
        (".html", b"<p>Intro</p><p>Details</p>", {"type": "html", "block_index": 1}),
        (
            ".docx",
            package({"word/document.xml": "<document><p/><p><r><t>Details</t></r></p></document>"}),
            {"type": "paragraph", "block_index": 1},
        ),
        (".pptx", presentation(False), {"type": "slide", "slide": 1, "block_index": 0}),
        (
            ".xlsx",
            presentation(True),
            {"type": "worksheet", "sheet": 1, "row": 5, "block_index": 0},
        ),
    ],
)
async def test_parser_to_compact_search_and_private_replay(extension, content, position):
    office = _chunk(office_result(extension, content), 5001)
    txt = _txt()
    for chunks in ([txt, office], [office]):
        reader = _reader(chunks)
        payload = await _search(reader)
        (record,) = payload["results"]
        (ref,) = payload["evidence_refs"]
        assert ref["chunk_id"] == record["chunk_id"] == chunks[0].chunk_id
        assert ref["snapshot_id"] == record["snapshot_id"] == str(SNAPSHOT)
        expected = (
            txt.locator
            if len(chunks) == 2
            else {**position, "char_start": 0, "char_end": len(office.text)}
        )
        selector = selection_messages("source", tuple(reader.last.evidence), max_items=1)
        assert json.loads(selector[1].content)["candidates"][0]["locator"] == expected
        plan = assemble_evidence_plan([record], [ref], budget=8192, estimator=len)
        assert plan.payload["results"][0]["locator"] == expected
        body = json.dumps(plan.payload)
        assert "PRIVATE_MARKER" not in body
        message = ModelMessage("tool", body, name="search_knowledge", tool_call_id="call")
        visible = visible_evidence_registry([message], plan.registry)
        assert visible["E1"]["reference"] == ref
        assert visible["E1"]["record"]["locator"]["private"] == "PRIVATE_MARKER"
        wrong = {**ref, "chunk_id": "another"}
        assert assemble_evidence_plan([record], [wrong], budget=8192, estimator=len) is None
        with pytest.raises(AgentHubError) as mismatch:
            visible_evidence_registry([message], {"E1": {"record": record, "reference": wrong}})
        assert mismatch.value.code == "RAG_EVIDENCE_MAPPING_INVALID"


@pytest.mark.parametrize(
    "locator",
    [
        {"type": "worksheet", "sheet": True},
        {"type": "slide", "slide": 0},
        {"type": "html", "block_index": -1},
        {"type": "paragraph", "char_start": "PRIVATE_MARKER"},
        {"type": "worksheet", "row": 0},
    ],
)
def test_office_position_rejects_invalid_coordinates(locator):
    with pytest.raises(ValueError):
        model_evidence_locator(locator)


def test_position_fields_do_not_cross_formats():
    assert model_evidence_locator(
        {"type": "html", "sheet": 5, "page": 4, "slide": 2, "row": 1, "block_index": 0}
    ) == {"type": "html", "block_index": 0}


@pytest.mark.asyncio
async def test_projection_failure_is_distinct_from_no_hits():
    reader = _reader([_txt()])
    reader.records[_txt().chunk_id][0].locator = {"type": "PRIVATE_MARKER"}
    with pytest.raises(ToolHandlerError) as error:
        await _search(reader)
    assert error.value.code == "RAG_EVIDENCE_PROJECTION_FAILED"
    assert "PRIVATE_MARKER" not in str(error.value)
    empty = await _search(_reader([]))
    assert empty["results"] == empty["evidence_refs"] == []


@pytest.mark.asyncio
async def test_strict_projection_distinguishes_budget_from_bad_pairing():
    payload = await _search(_reader([_txt()]))
    records, refs = payload["results"], payload["evidence_refs"]
    assert (
        assemble_evidence_plan(records, refs, budget=2, estimator=len, raise_on_invalid=True)
        is None
    )
    with pytest.raises(AgentHubError) as error:
        assemble_evidence_plan(
            records,
            [dict(refs[0], snapshot_id="wrong")],
            budget=8192,
            estimator=len,
            raise_on_invalid=True,
        )
    assert error.value.code == "RAG_EVIDENCE_PROJECTION_FAILED"
