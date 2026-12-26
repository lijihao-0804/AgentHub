"""Synthetic development fixtures, edition 1. Page indices below are source facts."""

import json
from unittest.mock import Mock
from uuid import UUID

import pytest

from packages.knowledge.parser import DocumentParseError, _parse_content
from packages.knowledge.structural_chunking import build_structural_chunks

REVISION_V1 = UUID("f52b068d-f85b-406c-b27f-e17a20569fec")
HEAD_V1 = (
    '<thead><tr><th rowspan="3">地区</th><th colspan="2">营收（万元）</th></tr>'
    '<tr><th colspan="2">2025</th></tr><tr><th>上半年</th><th>下半年</th></tr></thead>'
)
DATA_V1 = '<tr><td rowspan="2">华东</td><td>10.50</td><td>12</td></tr><tr><td>8</td><td>9</td></tr>'


def _table(page, caption, rows):
    return dict(
        type="table",
        page_idx=page,
        table_caption=[caption],
        table_body=f"<table>{rows}</table>",
        bbox=[4, 8, 500, 700],
    )


def _parse(items, limit=8192):
    return _parse_content(
        json.dumps(items).encode(), "application/json", max_pdf_pages=10, max_parsed_chars=limit
    )


def _value(block, column):
    cell = block.locator["cells"][column - 1]
    return block.text[cell["value_start"] : cell["char_end"]]


def test_continued_merged_table_v1():
    doc = _parse([_table(2, "表1 收入", HEAD_V1), _table(3, "表1 收入（续）", DATA_V1)])
    first, second = doc.blocks[-2:]
    assert (
        first.text
        == "地区: 华东 | 营收（万元） / 2025 / 上半年: 10.50 | 营收（万元） / 2025 / 下半年: 12"
    )
    assert [_value(first, i) for i in (1, 2, 3)] == ["华东", "10.50", "12"]
    assert [_value(second, i) for i in (1, 2, 3)] == ["华东", "8", "9"]
    assert second.locator["row"] == 2 and second.locator["page"] == 4
    assert second.locator["cells"][0]["row"] == 1
    assert second.locator["cells"][0]["row_end"] == 2
    assert first.locator["bbox"] == [4, 8, 500, 700]
    path = first.locator["cells"][1]["header_path"]
    assert [(p["page"], p["row"], p["column"], p["column_end"]) for p in path] == [
        (3, 1, 2, 3),
        (3, 2, 2, 3),
        (3, 3, 2, 2),
    ]
    assert first.locator["cells"][1]["unit"] == "万元"
    chunks = build_structural_chunks(REVISION_V1, doc, chunk_size_chars=32)
    (hit,) = [c for c in chunks if "10.50" in c.text]
    assert hit.locator["page"] == 4 and hit.locator["row"] == 1
    assert hit.locator["column_start"] == hit.locator["column_end"] == 2
    assert "万元" in hit.text and hit.locator["cells"][0]["header_path"] == path


@pytest.mark.parametrize(
    "page,title,rows",
    [
        (4, "表1 收入（续）", DATA_V1),
        (3, "表1 收入", DATA_V1),
        (3, "表2 收入（续）", DATA_V1),
        (3, "", DATA_V1),
        (3, "表1 收入（续）", "<tr><td>10</td><td>20</td></tr>"),
    ],
)
def test_no_inheritance_without_matching_source(page, title, rows):
    doc = _parse([_table(2, "表1 收入", HEAD_V1), _table(page, title, rows)])
    last = doc.blocks[-1]
    assert "万元" not in last.text
    assert all("header_path" not in cell for cell in last.locator["cells"])


def test_repeated_local_header_overrides_previous_page():
    local = HEAD_V1.replace("万元", "元")
    row = _parse([_table(2, "表1", HEAD_V1), _table(3, "表1（续）", local + DATA_V1)]).blocks[-1]
    assert "万元" not in row.text and "营收（元） / 2025 / 下半年: 9" in row.text
    cell = row.locator["cells"][2]
    assert cell["unit"] == "元" and all(p["page"] == 4 for p in cell["header_path"])


def test_text_v1_and_csv_have_no_inferred_pages():
    text = "普通段落  12 元。\r\n\r\n第二段 15 kg。"
    doc = _parse_content(text.encode(), "text/plain", max_pdf_pages=2, max_parsed_chars=100)
    chunks = build_structural_chunks(REVISION_V1, doc)
    assert len(chunks) == 2
    for chunk in chunks:
        loc = chunk.locator
        assert "page" not in loc and "cells" not in loc
        assert text[loc["char_start"] : loc["char_end"]] == chunk.text
    csv = _parse_content(
        "货品,重量(kg)\n甲,1.20".encode(), "text/csv", max_pdf_pages=2, max_parsed_chars=100
    )
    row = csv.blocks[-1]
    assert "page" not in row.locator and _value(row, 2) == "1.20"
    cell = row.locator["cells"][1]
    assert cell["unit"] == "kg" and "page" not in cell["header_path"][0]


@pytest.mark.parametrize("media", ["text/plain", "text/markdown", "text/csv"])
def test_no_blank_evidence(media):
    with pytest.raises(DocumentParseError) as error:
        _parse_content(b" \t\r\n", media, max_pdf_pages=1, max_parsed_chars=128)
    assert error.value.code == "PARSE_FAILED"


def test_blank_pdf_page_neither_creates_evidence_nor_renumbers_next_page(monkeypatch):
    blank, page = Mock(), Mock()
    blank.extract_text.return_value = " \t\n"
    page.extract_text.return_value = "原值 12.00"
    reader = Mock(pages=[blank, page])
    monkeypatch.setattr("pypdf.PdfReader", Mock(return_value=reader))
    doc = _parse_content(b"synthetic", "application/pdf", max_pdf_pages=3, max_parsed_chars=200)
    (block,) = doc.blocks
    assert block.text == "原值 12.00" and block.locator["page"] == 2
    reader.pages = [blank]
    with pytest.raises(DocumentParseError) as error:
        _parse_content(b"synthetic", "application/pdf", max_pdf_pages=3, max_parsed_chars=200)
    assert error.value.code == "PARSE_FAILED"


def test_intervening_content_breaks_continuation():
    doc = _parse(
        [
            _table(0, "表1", HEAD_V1),
            dict(type="text", page_idx=0, text="新章节"),
            _table(1, "表1（续）", DATA_V1),
        ]
    )
    assert doc.blocks[-1].text == "华东 | 8 | 9"


def test_ambiguous_merged_value_has_no_inferred_unit():
    rows = '<tr><th>质量(kg)</th><th>长度(m)</th></tr><tr><td colspan="2">NA</td></tr>'
    row = _parse([_table(1, "表1", rows)]).blocks[-1]
    (cell,) = row.locator["cells"]
    assert row.text == "NA" and "unit" not in cell and "header_path" not in cell
    assert (cell["column"], cell["column_end"]) == (1, 2)


def test_continued_labels_count_toward_character_limit():
    items = [_table(1, "表1", HEAD_V1), _table(2, "表1（续）", DATA_V1)]
    chars = sum(len(block.text) for block in _parse(items).blocks)
    assert _parse(items, chars) == _parse(items)
    with pytest.raises(DocumentParseError) as error:
        _parse(items, chars - 1)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_legacy_cell_offsets_without_value_start():
    doc = _parse_content(b"one,two\n1,2", "text/csv", max_pdf_pages=2, max_parsed_chars=100)
    for block in doc.blocks:
        for cell in block.locator["cells"]:
            cell.pop("value_start")
    chunks = build_structural_chunks(REVISION_V1, doc, chunk_size_chars=6)
    assert [chunk.text for chunk in chunks] == ["one", "two", "one: 1", "two: 2"]
