"""Deterministic CSV renderer for validated AgentHub artifacts.

Outputs UTF-8 with BOM (utf-8-sig) so Excel opens CJK/Unicode content cleanly.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from packages.artifacts.schemas import (
    ANALYSIS_FINDING,
    ANALYSIS_QUERY_RESULT,
    INCIDENT_REPORT,
    INCIDENT_TIMELINE,
    PAPER_SEARCH,
    PAPER_SHORTLIST,
    SUPPORT_HANDOFF,
)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _write_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_cell(v) for v in row])
    return buf.getvalue().encode("utf-8-sig")


def _papers_csv(papers: list[dict[str, Any]]) -> bytes:
    headers = [
        "paper_id",
        "title",
        "authors",
        "year",
        "venue",
        "citation_count",
        "doi",
        "url",
        "provenance_tool",
        "provenance_tool_call_id",
        "provenance_run_id",
    ]
    rows: list[list[Any]] = []
    for paper in papers:
        prov = paper.get("provenance") or {}
        rows.append(
            [
                paper.get("paper_id"),
                paper.get("title"),
                "; ".join(paper.get("authors") or []),
                paper.get("year"),
                paper.get("venue"),
                paper.get("citation_count"),
                paper.get("doi"),
                paper.get("url"),
                prov.get("tool_identity"),
                prov.get("tool_call_id"),
                prov.get("run_id"),
            ]
        )
    return _write_csv(headers, rows)


def _timeline_csv(entries: list[dict[str, Any]]) -> bytes:
    headers = [
        "at",
        "kind",
        "summary",
        "detail",
        "provenance_tool",
        "provenance_tool_call_id",
        "provenance_run_id",
    ]
    rows: list[list[Any]] = []
    for entry in entries:
        prov = entry.get("provenance") or {}
        rows.append(
            [
                entry.get("at"),
                entry.get("kind"),
                entry.get("summary"),
                entry.get("detail"),
                prov.get("tool_identity"),
                prov.get("tool_call_id"),
                prov.get("run_id"),
            ]
        )
    return _write_csv(headers, rows)


def render_csv(artifact_type: str, title: str, content: dict[str, Any]) -> bytes:
    """Render one validated artifact into UTF-8 BOM CSV bytes."""
    if artifact_type in (PAPER_SEARCH, PAPER_SHORTLIST):
        return _papers_csv(content.get("papers") or [])

    if artifact_type == INCIDENT_TIMELINE:
        return _timeline_csv(content.get("entries") or [])

    if artifact_type == INCIDENT_REPORT:
        entries = content.get("timeline") or []
        if entries:
            return _timeline_csv(entries)
        rows: list[list[Any]] = [
            ["title", title],
            ["incident_ref", content.get("incident_ref")],
            ["severity", content.get("severity")],
            ["summary", content.get("summary")],
            ["impact", content.get("impact")],
            ["root_cause", content.get("root_cause")],
            ["actions_taken", "; ".join(content.get("actions_taken") or [])],
            ["remaining_risks", "; ".join(content.get("remaining_risks") or [])],
        ]
        return _write_csv(["field", "value"], rows)

    if artifact_type == ANALYSIS_QUERY_RESULT:
        columns = list(content.get("columns") or [])
        rows = list(content.get("rows") or [])
        return _write_csv(columns, rows)

    if artifact_type == ANALYSIS_FINDING:
        queries = content.get("queries") or []
        if len(queries) == 1 and queries[0].get("columns"):
            return _write_csv(list(queries[0]["columns"]), list(queries[0].get("rows") or []))
        rows = [
            ["title", title],
            ["question", content.get("question")],
            ["conclusion", content.get("conclusion")],
            ["evidence", "; ".join(content.get("evidence") or [])],
            ["attached_queries", len(queries)],
        ]
        return _write_csv(["field", "value"], rows)

    if artifact_type == SUPPORT_HANDOFF:
        rows = [
            ["title", title],
            ["customer_ref", content.get("customer_ref")],
            ["case_ref", content.get("case_ref")],
            ["problem", content.get("problem")],
            ["checked", "; ".join(content.get("checked") or [])],
            ["findings", "; ".join(content.get("findings") or [])],
            ["recommended_action", content.get("recommended_action")],
            ["reason", content.get("reason")],
        ]
        return _write_csv(["field", "value"], rows)

    return _write_csv(["field", "value"], [[k, v] for k, v in sorted(content.items())])


__all__ = ["render_csv"]
