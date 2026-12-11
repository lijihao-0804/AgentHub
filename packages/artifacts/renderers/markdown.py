"""Deterministic Markdown renderer for validated AgentHub artifacts.

Every rendered document preserves provenance metadata verbatim so exported
reports remain auditable outside the platform.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from packages.artifacts.schemas import (
    ANALYSIS_FINDING,
    ANALYSIS_QUERY_RESULT,
    INCIDENT_REPORT,
    INCIDENT_TIMELINE,
    PAPER_SEARCH,
    PAPER_SHORTLIST,
    SUPPORT_HANDOFF,
)


def _escape_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("|", "\\|").replace("\n", "<br>")


def _md_table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    if not headers:
        return []
    lines = [
        "| " + " | ".join(_escape_cell(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        rendered_cells = " | ".join(_escape_cell(cell) for cell in padded[: len(headers)])
        lines.append(f"| {rendered_cells} |")
    return lines


def _format_provenance(provenance: dict[str, Any] | None) -> str:
    if not isinstance(provenance, dict):
        return ""
    parts = [
        f"tool=`{provenance.get('tool_identity', '')}`",
        f"call_id=`{provenance.get('tool_call_id', '')}`",
        f"run_id=`{provenance.get('run_id', '')}`",
    ]
    if provenance.get("step_sequence") is not None:
        parts.append(f"step={provenance['step_sequence']}")
    return ", ".join(parts)


def _header_block(
    *,
    artifact_type: str,
    title: str,
    artifact_id: UUID | str | None,
    created_at: datetime | None,
) -> list[str]:
    lines = [f"# {title}", ""]
    meta_rows: list[list[str]] = [["Type", f"`{artifact_type}`"]]
    if artifact_id is not None:
        meta_rows.append(["Artifact ID", f"`{artifact_id}`"])
    if created_at is not None:
        meta_rows.append(["Created At", created_at.isoformat()])
    lines.extend(_md_table(["Field", "Value"], meta_rows))
    lines.append("")
    return lines


def _render_papers_section(papers: list[dict[str, Any]]) -> list[str]:
    if not papers:
        return ["_No papers recorded._", ""]
    headers = ["Paper ID", "Title", "Authors", "Year", "Venue", "Citations", "DOI / URL"]
    rows: list[list[Any]] = []
    provenance_rows: list[list[Any]] = []
    for paper in papers:
        authors = ", ".join(paper.get("authors") or [])
        link = paper.get("doi") or paper.get("url") or ""
        rows.append(
            [
                paper.get("paper_id", ""),
                paper.get("title", ""),
                authors,
                paper.get("year") if paper.get("year") is not None else "",
                paper.get("venue") or "",
                paper.get("citation_count") if paper.get("citation_count") is not None else "",
                link,
            ]
        )
        prov = paper.get("provenance")
        if isinstance(prov, dict):
            provenance_rows.append(
                [
                    paper.get("paper_id", ""),
                    prov.get("tool_identity", ""),
                    prov.get("tool_call_id", ""),
                    prov.get("run_id", ""),
                    prov.get("step_sequence") if prov.get("step_sequence") is not None else "",
                ]
            )
    lines = ["## Papers", ""]
    lines.extend(_md_table(headers, rows))
    lines.append("")
    if provenance_rows:
        lines.extend(["## Provenance Appendix", ""])
        lines.extend(
            _md_table(
                ["Paper ID", "Tool", "Tool Call ID", "Run ID", "Step"],
                provenance_rows,
            )
        )
        lines.append("")
    return lines


def _render_paper_search(content: dict[str, Any]) -> list[str]:
    lines = ["## Search Parameters", ""]
    rows: list[list[Any]] = [
        ["Query", content.get("query", "")],
        ["Source", content.get("source", "")],
    ]
    if content.get("total") is not None:
        rows.append(["Reported Total", content["total"]])
    filters = content.get("filters") or {}
    if filters:
        rows.append(["Filters", f"`{json.dumps(filters, ensure_ascii=False, sort_keys=True)}`"])
    lines.extend(_md_table(["Parameter", "Value"], rows))
    lines.append("")
    lines.extend(_render_papers_section(content.get("papers") or []))
    return lines


def _render_paper_shortlist(content: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    note = content.get("note")
    if note:
        lines.extend(["## Notes", "", note, ""])
    lines.extend(_render_papers_section(content.get("papers") or []))
    return lines


def _render_timeline_entries(entries: list[dict[str, Any]], heading: str = "Timeline") -> list[str]:
    lines = [f"## {heading}", ""]
    if not entries:
        lines.extend(["_No timeline entries recorded._", ""])
        return lines
    rows: list[list[Any]] = []
    provenance_rows: list[list[Any]] = []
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
            provenance_rows.append(
                [
                    entry.get("at", ""),
                    entry.get("kind", ""),
                    prov.get("tool_identity", ""),
                    prov.get("tool_call_id", ""),
                    prov.get("run_id", ""),
                    prov.get("step_sequence") if prov.get("step_sequence") is not None else "",
                ]
            )
    lines.extend(_md_table(["Time", "Kind", "Summary", "Detail"], rows))
    lines.append("")
    if provenance_rows:
        lines.extend(["## Provenance Appendix", ""])
        lines.extend(
            _md_table(
                ["Time", "Kind", "Tool", "Tool Call ID", "Run ID", "Step"],
                provenance_rows,
            )
        )
        lines.append("")
    return lines


def _render_incident_timeline(content: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    meta: list[list[Any]] = []
    if content.get("incident_ref"):
        meta.append(["Incident Ref", content["incident_ref"]])
    if content.get("service"):
        meta.append(["Service", content["service"]])
    if meta:
        lines.extend(["## Scope", ""])
        lines.extend(_md_table(["Field", "Value"], meta))
        lines.append("")
    lines.extend(_render_timeline_entries(content.get("entries") or []))
    return lines


def _render_incident_report(content: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    meta: list[list[Any]] = []
    if content.get("incident_ref"):
        meta.append(["Incident Ref", content["incident_ref"]])
    if content.get("severity"):
        meta.append(["Severity", content["severity"]])
    if meta:
        lines.extend(["## Incident Metadata", ""])
        lines.extend(_md_table(["Field", "Value"], meta))
        lines.append("")

    lines.extend(["## Summary", "", content.get("summary", ""), ""])
    if content.get("impact"):
        lines.extend(["## Impact", "", content["impact"], ""])
    if content.get("root_cause"):
        lines.extend(["## Root Cause", "", content["root_cause"], ""])

    actions = content.get("actions_taken") or []
    if actions:
        lines.extend(["## Actions Taken", ""])
        lines.extend(f"- {item}" for item in actions)
        lines.append("")

    risks = content.get("remaining_risks") or []
    if risks:
        lines.extend(["## Remaining Risks", ""])
        lines.extend(f"- {item}" for item in risks)
        lines.append("")

    lines.extend(_render_timeline_entries(content.get("timeline") or [], heading="Timeline"))
    return lines


def _render_query_result(content: dict[str, Any], *, heading_level: str = "##") -> list[str]:
    lines: list[str] = []
    if content.get("question"):
        lines.extend([f"{heading_level} Question", "", content["question"], ""])

    if "sql" in content and content["sql"]:
        lines.extend([f"{heading_level} SQL", "", "```sql", content["sql"], "```", ""])
    elif "metric_arguments" in content:
        args_json = json.dumps(content["metric_arguments"], ensure_ascii=False, sort_keys=True)
        lines.extend([f"{heading_level} Metric Arguments", "", f"`{args_json}`", ""])

    columns = content.get("columns") or []
    rows = content.get("rows") or []
    lines.extend([f"{heading_level} Result Table", ""])
    if columns:
        lines.extend(_md_table(columns, rows))
    else:
        lines.append("_No columns returned._")
    lines.append("")

    meta_parts: list[str] = []
    if content.get("row_count") is not None:
        meta_parts.append(f"row_count={content['row_count']}")
    if content.get("truncated"):
        meta_parts.append("truncated=true")
    prov_text = _format_provenance(content.get("provenance"))
    if prov_text:
        meta_parts.append(prov_text)
    if meta_parts:
        lines.extend([f"> Provenance: {'; '.join(meta_parts)}", ""])
    return lines


def _render_analysis_finding(content: dict[str, Any]) -> list[str]:
    lines = [
        "## Question",
        "",
        content.get("question", ""),
        "",
        "## Conclusion",
        "",
        content.get("conclusion", ""),
        "",
    ]
    evidence = content.get("evidence") or []
    if evidence:
        lines.extend(["## Supporting Evidence", ""])
        lines.extend(f"- {item}" for item in evidence)
        lines.append("")

    queries = content.get("queries") or []
    if queries:
        lines.extend(["## Underlying Queries & Provenance", ""])
        for index, query in enumerate(queries, start=1):
            lines.extend([f"### Query {index}", ""])
            lines.extend(_render_query_result(query, heading_level="####"))
    return lines


def _render_support_handoff(content: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    meta: list[list[Any]] = []
    if content.get("customer_ref"):
        meta.append(["Customer Ref", content["customer_ref"]])
    if content.get("case_ref"):
        meta.append(["Case Ref", content["case_ref"]])
    if content.get("reason"):
        meta.append(["Escalation Reason", content["reason"]])
    if meta:
        lines.extend(["## Case Metadata", ""])
        lines.extend(_md_table(["Field", "Value"], meta))
        lines.append("")

    lines.extend(["## Problem", "", content.get("problem", ""), ""])
    checked = content.get("checked") or []
    if checked:
        lines.extend(["## Checked", ""])
        lines.extend(f"- {item}" for item in checked)
        lines.append("")

    findings = content.get("findings") or []
    if findings:
        lines.extend(["## Findings", ""])
        lines.extend(f"- {item}" for item in findings)
        lines.append("")

    lines.extend(["## Recommended Action", "", content.get("recommended_action", ""), ""])
    return lines


def render_markdown(
    artifact_type: str,
    title: str,
    content: dict[str, Any],
    *,
    artifact_id: UUID | str | None = None,
    created_at: datetime | None = None,
) -> str:
    """Render one validated artifact into deterministic Markdown."""
    lines = _header_block(
        artifact_type=artifact_type,
        title=title,
        artifact_id=artifact_id,
        created_at=created_at,
    )
    if artifact_type == PAPER_SEARCH:
        lines.extend(_render_paper_search(content))
    elif artifact_type == PAPER_SHORTLIST:
        lines.extend(_render_paper_shortlist(content))
    elif artifact_type == INCIDENT_TIMELINE:
        lines.extend(_render_incident_timeline(content))
    elif artifact_type == INCIDENT_REPORT:
        lines.extend(_render_incident_report(content))
    elif artifact_type == ANALYSIS_QUERY_RESULT:
        lines.extend(_render_query_result(content))
    elif artifact_type == ANALYSIS_FINDING:
        lines.extend(_render_analysis_finding(content))
    elif artifact_type == SUPPORT_HANDOFF:
        lines.extend(_render_support_handoff(content))
    else:
        lines.extend(
            [
                "## Content",
                "",
                "```json",
                json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True),
                "```",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


__all__ = ["render_markdown"]
