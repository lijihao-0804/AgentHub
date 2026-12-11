"""Grounded, provenance-preserving structured report draft builder.

Assembles an editable draft for human review strictly from persisted thread
artifacts and recorded user turns. Drafts are never persisted automatically:
the user inspects, edits, and explicitly saves them through the normal artifact
creation endpoint.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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
    validate_artifact_content,
)
from packages.core.errors.exceptions import AgentHubError

DRAFTABLE_TYPES = frozenset(
    {
        INCIDENT_REPORT,
        ANALYSIS_FINDING,
        SUPPORT_HANDOFF,
        PAPER_SHORTLIST,
    }
)

ARTIFACT_DRAFT_TYPE_UNSUPPORTED = "ARTIFACT_DRAFT_TYPE_UNSUPPORTED"


@dataclass(frozen=True, slots=True)
class SourceArtifactRecord:
    id: UUID
    type: str
    title: str
    content: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DraftReport:
    type: str
    title: str
    content: dict[str, Any]
    source_artifact_ids: tuple[UUID, ...]
    evidence_count: int
    warnings: tuple[str, ...]


def _clip(text: str, limit: int = 200) -> str:
    clean = " ".join(text.strip().split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _draft_incident_report(
    *,
    thread_title: str,
    sources: Sequence[SourceArtifactRecord],
    turn_inputs: Sequence[str],
) -> DraftReport:
    timeline_sources = [s for s in sources if s.type == INCIDENT_TIMELINE]
    entries: list[dict[str, Any]] = []
    incident_ref: str | None = None
    services: list[str] = []
    seen_services: set[str] = set()

    for src in timeline_sources:
        content = src.content or {}
        if incident_ref is None and isinstance(content.get("incident_ref"), str):
            ref = content["incident_ref"].strip()
            if ref:
                incident_ref = ref
        svc = content.get("service")
        if isinstance(svc, str) and svc.strip() and svc.strip() not in seen_services:
            seen_services.add(svc.strip())
            services.append(svc.strip())
        for entry in content.get("entries") or []:
            if isinstance(entry, dict):
                entries.append(dict(entry))

    entries.sort(key=lambda item: str(item.get("at") or ""))

    actions_taken: list[str] = []
    metric_summaries: list[str] = []
    deployment_summaries: list[str] = []
    for entry in entries:
        kind = entry.get("kind")
        summary = str(entry.get("summary") or "").strip()
        at = str(entry.get("at") or "").strip()
        if not summary:
            continue
        if kind == "ACTION":
            actions_taken.append(f"[{at}] {summary}" if at else summary)
        elif kind == "METRIC":
            metric_summaries.append(f"[{at}] {summary}" if at else summary)
        elif kind in ("DEPLOYMENT", "COMMIT"):
            deployment_summaries.append(f"[{at}] {summary}" if at else summary)

    warnings: list[str] = []
    if not entries:
        warnings.append(
            "No recorded incident.timeline artifacts were found on this thread; "
            "verify observations before saving."
        )
    warnings.append("Confirm severity, root cause, and remaining risks before saving.")

    svc_label = ", ".join(services) if services else "target service"
    summary_parts: list[str] = []
    if entries:
        first_at = entries[0].get("at", "")
        last_at = entries[-1].get("at", "")
        summary_parts.append(
            f"Recorded {len(entries)} timeline event(s) for {svc_label} "
            f"from {first_at} to {last_at}."
        )
        if metric_summaries:
            summary_parts.append(f"Key symptom: {metric_summaries[0]}.")
        if deployment_summaries:
            summary_parts.append(f"Observed change: {deployment_summaries[0]}.")
    elif turn_inputs:
        summary_parts.append(f"Draft report for: {_clip(turn_inputs[0], 300)}")
    else:
        summary_parts.append(f"Draft incident report for {thread_title}.")

    impact = metric_summaries[0] if metric_summaries else None
    title_base = incident_ref or (f"Incident Report: {svc_label}" if services else thread_title)
    raw_content: dict[str, Any] = {
        "incident_ref": incident_ref,
        "severity": None,
        "summary": " ".join(summary_parts),
        "impact": impact,
        "timeline": entries,
        "root_cause": None,
        "actions_taken": actions_taken,
        "remaining_risks": [],
    }
    validated = validate_artifact_content(INCIDENT_REPORT, raw_content)
    return DraftReport(
        type=INCIDENT_REPORT,
        title=_clip(title_base, 200),
        content=validated,
        source_artifact_ids=tuple(s.id for s in timeline_sources),
        evidence_count=len(entries),
        warnings=tuple(warnings),
    )


def _summarize_query_row(columns: list[str], row: list[Any]) -> str:
    pairs = [f"{col}={val}" for col, val in zip(columns, row, strict=False)]
    return ", ".join(pairs[:6])


def _draft_analysis_finding(
    *,
    thread_title: str,
    sources: Sequence[SourceArtifactRecord],
    turn_inputs: Sequence[str],
) -> DraftReport:
    query_sources = [s for s in sources if s.type == ANALYSIS_QUERY_RESULT]
    queries: list[dict[str, Any]] = []
    evidence: list[str] = []
    warnings: list[str] = []
    question: str | None = None
    any_truncated = False

    for idx, src in enumerate(query_sources, start=1):
        content = dict(src.content or {})
        queries.append(content)
        q_val = content.get("question")
        if question is None and isinstance(q_val, str) and q_val.strip():
            question = q_val.strip()
        columns = list(content.get("columns") or [])
        rows = list(content.get("rows") or [])
        row_count = content.get("row_count")
        count_label = row_count if row_count is not None else len(rows)
        tool_name = (content.get("provenance") or {}).get("tool_identity", "query")
        preview = _summarize_query_row(columns, rows[0]) if rows and columns else "no rows"
        item = f"Query {idx} ({tool_name}): {count_label} row(s); sample: {preview}"
        if content.get("truncated"):
            any_truncated = True
            item += " [truncated]"
        evidence.append(item)

    if question is None:
        latest_turn = turn_inputs[-1].strip() if turn_inputs else ""
        question = latest_turn or thread_title

    if not queries:
        warnings.append(
            "No recorded analysis.query_result artifacts were found on this thread; "
            "run a warehouse query before finalizing."
        )
        conclusion = (
            f"Pending warehouse query results for: {_clip(question, 240)}. "
            "Review and update this conclusion with verified figures."
        )
    else:
        if any_truncated:
            warnings.append("One or more attached query results were truncated; verify full scope.")
        warnings.append(
            "Review the drafted conclusion against the attached query tables before saving."
        )
        plural = "y" if len(queries) == 1 else "ies"
        conclusion = (
            f"Based on {len(queries)} recorded warehouse quer{plural}, "
            "key observed outputs are attached below for review."
        )

    raw_content: dict[str, Any] = {
        "question": question,
        "conclusion": conclusion,
        "evidence": evidence,
        "queries": queries,
    }
    validated = validate_artifact_content(ANALYSIS_FINDING, raw_content)
    return DraftReport(
        type=ANALYSIS_FINDING,
        title=_clip(question, 200),
        content=validated,
        source_artifact_ids=tuple(s.id for s in query_sources),
        evidence_count=len(queries),
        warnings=tuple(warnings),
    )


def _draft_support_handoff(
    *,
    thread_title: str,
    sources: Sequence[SourceArtifactRecord],
    turn_inputs: Sequence[str],
    run_outputs: Sequence[str],
) -> DraftReport:
    prior_handoffs = [s for s in sources if s.type == SUPPORT_HANDOFF]
    customer_ref: str | None = None
    case_ref: str | None = None
    checked: list[str] = []
    findings: list[str] = []
    source_ids: list[UUID] = []

    if prior_handoffs:
        latest = prior_handoffs[0]
        source_ids.append(latest.id)
        content = latest.content or {}
        if isinstance(content.get("customer_ref"), str) and content["customer_ref"].strip():
            customer_ref = content["customer_ref"].strip()
        if isinstance(content.get("case_ref"), str) and content["case_ref"].strip():
            case_ref = content["case_ref"].strip()
        for item in content.get("checked") or []:
            if isinstance(item, str) and item.strip():
                checked.append(item.strip())
        for item in content.get("findings") or []:
            if isinstance(item, str) and item.strip():
                findings.append(item.strip())

    if turn_inputs:
        problem = _clip(turn_inputs[0], 500)
        if not checked:
            checked.append(f"Reviewed {len(turn_inputs)} customer turn(s) in this thread.")
    else:
        problem = _clip(thread_title, 500)

    if run_outputs and not findings:
        findings.append(f"Latest agent response summary: {_clip(run_outputs[-1], 400)}")

    warnings = [
        "Verify customer_ref, case_ref, and recommended_action before escalating "
        "to a human operator."
    ]
    if not prior_handoffs and not run_outputs:
        warnings.append("No prior agent outputs or handoffs were recorded on this thread yet.")

    raw_content: dict[str, Any] = {
        "customer_ref": customer_ref,
        "case_ref": case_ref,
        "problem": problem,
        "checked": checked,
        "findings": findings,
        "recommended_action": "Review recorded findings and confirm the next customer action.",
        "reason": "Escalated from thread review draft.",
    }
    validated = validate_artifact_content(SUPPORT_HANDOFF, raw_content)
    return DraftReport(
        type=SUPPORT_HANDOFF,
        title=_clip(problem, 200),
        content=validated,
        source_artifact_ids=tuple(source_ids),
        evidence_count=len(checked) + len(findings),
        warnings=tuple(warnings),
    )


def _draft_paper_shortlist(
    *,
    thread_title: str,
    sources: Sequence[SourceArtifactRecord],
) -> DraftReport:
    search_sources = [s for s in sources if s.type == PAPER_SEARCH]
    seen_ids: set[str] = set()
    papers: list[dict[str, Any]] = []
    queries: list[str] = []

    for src in search_sources:
        content = src.content or {}
        query = content.get("query")
        if isinstance(query, str) and query.strip():
            queries.append(query.strip())
        for paper in content.get("papers") or []:
            if not isinstance(paper, dict):
                continue
            pid = paper.get("paper_id")
            if not isinstance(pid, str) or pid in seen_ids:
                continue
            seen_ids.add(pid)
            papers.append(dict(paper))

    papers.sort(
        key=lambda p: (
            p.get("citation_count") is None,
            -(p.get("citation_count") or 0),
            str(p.get("paper_id") or ""),
        )
    )
    capped = papers[:50]

    warnings: list[str] = []
    if not capped:
        warnings.append("No recorded research.paper_search artifacts were found on this thread.")
    else:
        warnings.append(
            f"Pre-populated {len(capped)} deduplicated paper(s) from {len(search_sources)} search "
            "artifact(s); prune and annotate before saving."
        )

    note = (
        f"Draft shortlist compiled from {len(search_sources)} search(es): " + "; ".join(queries[:3])
        if queries
        else f"Draft shortlist for {thread_title}."
    )
    raw_content: dict[str, Any] = {"note": note, "papers": capped}
    validated = validate_artifact_content(PAPER_SHORTLIST, raw_content)
    return DraftReport(
        type=PAPER_SHORTLIST,
        title=_clip(f"Shortlist Draft: {thread_title}", 200),
        content=validated,
        source_artifact_ids=tuple(s.id for s in search_sources),
        evidence_count=len(capped),
        warnings=tuple(warnings),
    )


def build_report_draft(
    target_type: str,
    *,
    thread_title: str,
    sources: Sequence[SourceArtifactRecord],
    turn_inputs: Sequence[str] = (),
    run_outputs: Sequence[str] = (),
) -> DraftReport:
    """Build a schema-validated, provenance-preserving draft for a report artifact."""
    if target_type not in DRAFTABLE_TYPES:
        raise AgentHubError(
            ARTIFACT_DRAFT_TYPE_UNSUPPORTED,
            f"Drafting is not supported for artifact type '{target_type}'.",
            422,
        )
    if target_type == INCIDENT_REPORT:
        return _draft_incident_report(
            thread_title=thread_title,
            sources=sources,
            turn_inputs=turn_inputs,
        )
    if target_type == ANALYSIS_FINDING:
        return _draft_analysis_finding(
            thread_title=thread_title,
            sources=sources,
            turn_inputs=turn_inputs,
        )
    if target_type == SUPPORT_HANDOFF:
        return _draft_support_handoff(
            thread_title=thread_title,
            sources=sources,
            turn_inputs=turn_inputs,
            run_outputs=run_outputs,
        )
    return _draft_paper_shortlist(thread_title=thread_title, sources=sources)


__all__ = [
    "ARTIFACT_DRAFT_TYPE_UNSUPPORTED",
    "DRAFTABLE_TYPES",
    "DraftReport",
    "SourceArtifactRecord",
    "build_report_draft",
]
