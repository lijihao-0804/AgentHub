"""Deterministic zero-dependency Word (.docx / OOXML) renderer for artifacts.

Produces valid ECMA-376 OpenXML packages using only the Python standard library
(``zipfile`` + ``xml.sax.saxutils``), avoiding third-party C extensions while
guaranteeing structured headings, styled tables, bullet lists, CJK/Unicode text,
and verbatim provenance preservation.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime
from typing import Any
from uuid import UUID
from xml.sax.saxutils import escape

from packages.artifacts.schemas import (
    ANALYSIS_FINDING,
    ANALYSIS_QUERY_RESULT,
    INCIDENT_REPORT,
    INCIDENT_TIMELINE,
    PAPER_SEARCH,
    PAPER_SHORTLIST,
    SUPPORT_HANDOFF,
)

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
    '  <Default Extension="rels"'
    ' ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
    '  <Default Extension="xml" ContentType="application/xml"/>\n'
    '  <Override PartName="/word/document.xml"'
    ' ContentType="application/vnd.openxmlformats-officedocument.'
    'wordprocessingml.document.main+xml"/>\n'
    '  <Override PartName="/word/styles.xml"'
    ' ContentType="application/vnd.openxmlformats-officedocument.'
    'wordprocessingml.styles+xml"/>\n'
    "</Types>\n"
)

_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
    '  <Relationship Id="rId1"'
    ' Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"'
    ' Target="word/document.xml"/>\n'
    "</Relationships>\n"
)

_DOC_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
    '  <Relationship Id="rId1"'
    ' Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"'
    ' Target="styles.xml"/>\n'
    "</Relationships>\n"
)

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:rPr>
      <w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft YaHei"/>
      <w:sz w:val="21"/>
    </w:rPr>
    <w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr><w:spacing w:before="240" w:after="120"/></w:pPr>
    <w:rPr><w:b/><w:color w:val="1F2937"/><w:sz w:val="36"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr><w:spacing w:before="200" w:after="80"/></w:pPr>
    <w:rPr><w:b/><w:color w:val="1F2937"/><w:sz w:val="28"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr><w:spacing w:before="160" w:after="60"/></w:pPr>
    <w:rPr><w:b/><w:color w:val="374151"/><w:sz w:val="24"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading4">
    <w:name w:val="heading 4"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr><w:spacing w:before="120" w:after="40"/></w:pPr>
    <w:rPr><w:b/><w:color w:val="4B5563"/><w:sz w:val="22"/></w:rPr>
  </w:style>
</w:styles>
"""


def _xml_text(value: Any) -> str:
    if value is None:
        return ""
    # Strip ASCII control characters disallowed in XML 1.0 except tab/LF/CR.
    raw = str(value).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in raw if ch in ("\t", "\n") or ord(ch) >= 0x20)
    return escape(cleaned)


class _DocxBuilder:
    """Minimal deterministic OOXML document body builder."""

    def __init__(self) -> None:
        self._blocks: list[str] = []

    def add_heading(self, text: str, *, level: int = 1) -> None:
        bounded = max(1, min(level, 4))
        self._blocks.append(
            f'<w:p><w:pPr><w:pStyle w:val="Heading{bounded}"/></w:pPr>'
            f'<w:r><w:t xml:space="preserve">{_xml_text(text)}</w:t></w:r></w:p>'
        )

    def add_paragraph(
        self,
        text: str,
        *,
        bold: bool = False,
        italic: bool = False,
        monospace: bool = False,
    ) -> None:
        rpr_parts: list[str] = []
        if bold:
            rpr_parts.append("<w:b/>")
        if italic:
            rpr_parts.append("<w:i/>")
        if monospace:
            rpr_parts.append('<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>')
            rpr_parts.append('<w:sz w:val="18"/>')
        rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""
        lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        runs: list[str] = []
        for idx, line in enumerate(lines):
            if idx > 0:
                runs.append("<w:r><w:br/></w:r>")
            runs.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_text(line)}</w:t></w:r>')
        self._blocks.append(f"<w:p>{''.join(runs)}</w:p>")

    def add_bullets(self, items: list[str]) -> None:
        for item in items:
            self._blocks.append(
                '<w:p><w:pPr><w:ind w:left="360"/></w:pPr>'
                f'<w:r><w:t xml:space="preserve">\u2022 {_xml_text(item)}</w:t></w:r></w:p>'
            )

    def add_table(self, headers: list[str], rows: list[list[Any]]) -> None:
        if not headers:
            return
        borders = (
            "<w:tblBorders>"
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E5E7EB"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E5E7EB"/>'
            "</w:tblBorders>"
        )
        tbl_rows: list[str] = []
        header_cells = "".join(
            '<w:tc><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/></w:tcPr>'
            f'<w:p><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{_xml_text(h)}'
            "</w:t></w:r></w:p></w:tc>"
            for h in headers
        )
        tbl_rows.append(f"<w:tr>{header_cells}</w:tr>")
        for row in rows:
            padded = list(row) + [""] * max(0, len(headers) - len(row))
            cells = "".join(
                f'<w:tc><w:p><w:r><w:t xml:space="preserve">{_xml_text(cell)}'
                "</w:t></w:r></w:p></w:tc>"
                for cell in padded[: len(headers)]
            )
            tbl_rows.append(f"<w:tr>{cells}</w:tr>")
        self._blocks.append(
            f"<w:tbl><w:tblPr>{borders}</w:tblPr>{''.join(tbl_rows)}</w:tbl>"
        )

    def to_bytes(self) -> bytes:
        document_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{''.join(self._blocks)}<w:sectPr/></w:body>"
            "</w:document>"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
            archive.writestr("_rels/.rels", _ROOT_RELS_XML)
            archive.writestr("word/_rels/document.xml.rels", _DOC_RELS_XML)
            archive.writestr("word/styles.xml", _STYLES_XML)
            archive.writestr("word/document.xml", document_xml)
        return buf.getvalue()


def _format_provenance(provenance: dict[str, Any] | None) -> str:
    if not isinstance(provenance, dict):
        return ""
    parts = [
        f"tool={provenance.get('tool_identity', '')}",
        f"call_id={provenance.get('tool_call_id', '')}",
        f"run_id={provenance.get('run_id', '')}",
    ]
    if provenance.get("step_sequence") is not None:
        parts.append(f"step={provenance['step_sequence']}")
    return ", ".join(parts)


def _render_papers(doc: _DocxBuilder, papers: list[dict[str, Any]]) -> None:
    doc.add_heading("Papers", level=2)
    if not papers:
        doc.add_paragraph("No papers recorded.")
        return
    headers = ["Paper ID", "Title", "Authors", "Year", "Venue", "Citations", "DOI / URL"]
    rows: list[list[Any]] = []
    prov_rows: list[list[Any]] = []
    for paper in papers:
        rows.append(
            [
                paper.get("paper_id", ""),
                paper.get("title", ""),
                ", ".join(paper.get("authors") or []),
                paper.get("year") if paper.get("year") is not None else "",
                paper.get("venue") or "",
                paper.get("citation_count") if paper.get("citation_count") is not None else "",
                paper.get("doi") or paper.get("url") or "",
            ]
        )
        prov = paper.get("provenance")
        if isinstance(prov, dict):
            prov_rows.append(
                [
                    paper.get("paper_id", ""),
                    prov.get("tool_identity", ""),
                    prov.get("tool_call_id", ""),
                    prov.get("run_id", ""),
                    prov.get("step_sequence") if prov.get("step_sequence") is not None else "",
                ]
            )
    doc.add_table(headers, rows)
    if prov_rows:
        doc.add_heading("Provenance Appendix", level=2)
        doc.add_table(["Paper ID", "Tool", "Tool Call ID", "Run ID", "Step"], prov_rows)


def _render_timeline(
    doc: _DocxBuilder, entries: list[dict[str, Any]], heading: str = "Timeline"
) -> None:
    doc.add_heading(heading, level=2)
    if not entries:
        doc.add_paragraph("No timeline entries recorded.")
        return
    rows: list[list[Any]] = []
    prov_rows: list[list[Any]] = []
    for entry in entries:
        rows.append(
            [
                entry.get("at", ""),
                entry.get("kind", ""),
                entry.get("summary", ""),
                entry.get("detail") or "",
            ]
        )
        prov = entry.get("provenance")
        if isinstance(prov, dict):
            prov_rows.append(
                [
                    entry.get("at", ""),
                    entry.get("kind", ""),
                    prov.get("tool_identity", ""),
                    prov.get("tool_call_id", ""),
                    prov.get("run_id", ""),
                    prov.get("step_sequence") if prov.get("step_sequence") is not None else "",
                ]
            )
    doc.add_table(["Time", "Kind", "Summary", "Detail"], rows)
    if prov_rows:
        doc.add_heading("Provenance Appendix", level=2)
        doc.add_table(["Time", "Kind", "Tool", "Tool Call ID", "Run ID", "Step"], prov_rows)


def _render_query_result(doc: _DocxBuilder, content: dict[str, Any], *, level: int = 2) -> None:
    if content.get("question"):
        doc.add_heading("Question", level=level)
        doc.add_paragraph(content["question"])
    if content.get("sql"):
        doc.add_heading("SQL", level=level)
        doc.add_paragraph(content["sql"], monospace=True)
    elif "metric_arguments" in content:
        doc.add_heading("Metric Arguments", level=level)
        doc.add_paragraph(
            json.dumps(content["metric_arguments"], ensure_ascii=False, sort_keys=True),
            monospace=True,
        )

    doc.add_heading("Result Table", level=level)
    columns = content.get("columns") or []
    rows = content.get("rows") or []
    if columns:
        doc.add_table(columns, rows)
    else:
        doc.add_paragraph("No columns returned.")

    meta_parts: list[str] = []
    if content.get("row_count") is not None:
        meta_parts.append(f"row_count={content['row_count']}")
    if content.get("truncated"):
        meta_parts.append("truncated=true")
    prov_text = _format_provenance(content.get("provenance"))
    if prov_text:
        meta_parts.append(prov_text)
    if meta_parts:
        doc.add_paragraph(f"Provenance: {'; '.join(meta_parts)}", italic=True)


def render_docx(
    artifact_type: str,
    title: str,
    content: dict[str, Any],
    *,
    artifact_id: UUID | str | None = None,
    created_at: datetime | None = None,
) -> bytes:
    """Render one validated artifact into a deterministic Word (.docx) binary."""
    doc = _DocxBuilder()
    doc.add_heading(title, level=1)

    meta_rows: list[list[Any]] = [["Type", artifact_type]]
    if artifact_id is not None:
        meta_rows.append(["Artifact ID", str(artifact_id)])
    if created_at is not None:
        meta_rows.append(["Created At", created_at.isoformat()])
    doc.add_table(["Field", "Value"], meta_rows)

    if artifact_type == PAPER_SEARCH:
        doc.add_heading("Search Parameters", level=2)
        rows: list[list[Any]] = [
            ["Query", content.get("query", "")],
            ["Source", content.get("source", "")],
        ]
        if content.get("total") is not None:
            rows.append(["Reported Total", content["total"]])
        if content.get("filters"):
            rows.append(
                ["Filters", json.dumps(content["filters"], ensure_ascii=False, sort_keys=True)]
            )
        doc.add_table(["Parameter", "Value"], rows)
        _render_papers(doc, content.get("papers") or [])

    elif artifact_type == PAPER_SHORTLIST:
        if content.get("note"):
            doc.add_heading("Notes", level=2)
            doc.add_paragraph(content["note"])
        _render_papers(doc, content.get("papers") or [])

    elif artifact_type == INCIDENT_TIMELINE:
        scope: list[list[Any]] = []
        if content.get("incident_ref"):
            scope.append(["Incident Ref", content["incident_ref"]])
        if content.get("service"):
            scope.append(["Service", content["service"]])
        if scope:
            doc.add_heading("Scope", level=2)
            doc.add_table(["Field", "Value"], scope)
        _render_timeline(doc, content.get("entries") or [])

    elif artifact_type == INCIDENT_REPORT:
        meta: list[list[Any]] = []
        if content.get("incident_ref"):
            meta.append(["Incident Ref", content["incident_ref"]])
        if content.get("severity"):
            meta.append(["Severity", content["severity"]])
        if meta:
            doc.add_heading("Incident Metadata", level=2)
            doc.add_table(["Field", "Value"], meta)
        doc.add_heading("Summary", level=2)
        doc.add_paragraph(content.get("summary", ""))
        if content.get("impact"):
            doc.add_heading("Impact", level=2)
            doc.add_paragraph(content["impact"])
        if content.get("root_cause"):
            doc.add_heading("Root Cause", level=2)
            doc.add_paragraph(content["root_cause"])
        if content.get("actions_taken"):
            doc.add_heading("Actions Taken", level=2)
            doc.add_bullets(content["actions_taken"])
        if content.get("remaining_risks"):
            doc.add_heading("Remaining Risks", level=2)
            doc.add_bullets(content["remaining_risks"])
        _render_timeline(doc, content.get("timeline") or [])

    elif artifact_type == ANALYSIS_QUERY_RESULT:
        _render_query_result(doc, content, level=2)

    elif artifact_type == ANALYSIS_FINDING:
        doc.add_heading("Question", level=2)
        doc.add_paragraph(content.get("question", ""))
        doc.add_heading("Conclusion", level=2)
        doc.add_paragraph(content.get("conclusion", ""))
        if content.get("evidence"):
            doc.add_heading("Supporting Evidence", level=2)
            doc.add_bullets(content["evidence"])
        queries = content.get("queries") or []
        if queries:
            doc.add_heading("Underlying Queries & Provenance", level=2)
            for idx, query in enumerate(queries, start=1):
                doc.add_heading(f"Query {idx}", level=3)
                _render_query_result(doc, query, level=4)

    elif artifact_type == SUPPORT_HANDOFF:
        meta = []
        if content.get("customer_ref"):
            meta.append(["Customer Ref", content["customer_ref"]])
        if content.get("case_ref"):
            meta.append(["Case Ref", content["case_ref"]])
        if content.get("reason"):
            meta.append(["Escalation Reason", content["reason"]])
        if meta:
            doc.add_heading("Case Metadata", level=2)
            doc.add_table(["Field", "Value"], meta)
        doc.add_heading("Problem", level=2)
        doc.add_paragraph(content.get("problem", ""))
        if content.get("checked"):
            doc.add_heading("Checked", level=2)
            doc.add_bullets(content["checked"])
        if content.get("findings"):
            doc.add_heading("Findings", level=2)
            doc.add_bullets(content["findings"])
        doc.add_heading("Recommended Action", level=2)
        doc.add_paragraph(content.get("recommended_action", ""))

    return doc.to_bytes()


__all__ = ["render_docx"]
