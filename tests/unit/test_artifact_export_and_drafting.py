"""Unit and route tests for deterministic Artifact export and structured report drafting."""

from __future__ import annotations

import csv
import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from apps.api.routes import artifacts as artifacts_routes
from packages.artifacts.drafting import (
    ARTIFACT_DRAFT_TYPE_UNSUPPORTED,
    SourceArtifactRecord,
    build_report_draft,
)
from packages.artifacts.models import Artifact
from packages.artifacts.renderers import (
    ARTIFACT_EXPORT_FORMAT_UNSUPPORTED,
    EXPORT_FORMAT_CSV,
    EXPORT_FORMAT_DOCX,
    EXPORT_FORMAT_MD,
    render_artifact_export,
)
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
from packages.artifacts.service import ArtifactService
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS, VIEWER_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)

RUN_ID = str(UUID("11111111-1111-1111-1111-111111111111"))
CREATED_AT = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

PROVENANCE = {
    "run_id": RUN_ID,
    "tool_call_id": "call-prov-1",
    "tool_identity": "warehouse.query_sql",
    "step_sequence": 4,
}


def _sample_artifacts() -> dict[str, tuple[str, dict]]:
    query_result = {
        "question": "Compare registration conversion by platform",
        "sql": "SELECT platform, count(*) AS cnt FROM signups GROUP BY platform",
        "columns": ["platform", "cnt"],
        "rows": [["ios", 454], ["android", 312]],
        "row_count": 2,
        "truncated": False,
        "provenance": dict(PROVENANCE),
    }
    timeline_entry = {
        "at": "2026-03-14T21:01:00Z",
        "kind": "DEPLOYMENT",
        "summary": "Deployed checkout-api 5.4.2 & updated pool",
        "detail": "commit abc123 <prod>",
        "provenance": {
            "run_id": RUN_ID,
            "tool_call_id": "call-dep-1",
            "tool_identity": "ops.get_deployments",
            "step_sequence": 2,
        },
    }
    paper = {
        "paper_id": "openalex:W100",
        "title": "Reliable Satellite Routing & Recovery",
        "authors": ["A. Author", "B. Researcher"],
        "year": 2025,
        "venue": "IEEE TNSM",
        "doi": "10.1109/test.2025.01",
        "abstract": "Abstract text.",
        "url": "https://example.org/w100",
        "citation_count": 88,
        "provenance": {
            "run_id": RUN_ID,
            "tool_call_id": "call-lit-1",
            "tool_identity": "literature.search_papers",
            "step_sequence": 1,
        },
    }
    return {
        PAPER_SEARCH: (
            "文献检索结果",
            {
                "query": "satellite link recovery",
                "source": "openalex",
                "filters": {"year_from": 2022},
                "total": 12,
                "papers": [paper],
            },
        ),
        PAPER_SHORTLIST: (
            "Shortlist 2026",
            {"note": "Top picks for review", "papers": [paper]},
        ),
        INCIDENT_TIMELINE: (
            "Checkout 5xx Timeline",
            {
                "incident_ref": "INC-2026-091",
                "service": "checkout-api",
                "entries": [timeline_entry],
            },
        ),
        INCIDENT_REPORT: (
            "故障复盘报告 INC-2026-091",
            {
                "incident_ref": "INC-2026-091",
                "severity": "SEV-2",
                "summary": "5xx spiked after 5.4.2 rollout.",
                "impact": "Checkout error rate reached 31%.",
                "timeline": [timeline_entry],
                "root_cause": "DB connection pool reduced from 50 to 5.",
                "actions_taken": ["Rolled back to 5.4.1."],
                "remaining_risks": ["Config still present on main branch."],
            },
        ),
        ANALYSIS_QUERY_RESULT: ("Signup Counts", query_result),
        ANALYSIS_FINDING: (
            "iOS vs Android 转化分析",
            {
                "question": "Which platform had more signups?",
                "conclusion": "iOS led with 454 signups vs 312 on Android.",
                "evidence": ["ios=454, android=312"],
                "queries": [query_result],
            },
        ),
        SUPPORT_HANDOFF: (
            "客服升级交接单",
            {
                "customer_ref": "CUST-42",
                "case_ref": "CASE-99",
                "problem": "Refund approved 10 days ago but not settled.",
                "checked": ["Checked order ORD-1", "Verified refund status"],
                "findings": ["Dispatch timestamp is missing."],
                "recommended_action": "Escalate to payments ops to trace settlement.",
                "reason": "Missing dispatch confirmation",
            },
        ),
    }


@pytest.mark.parametrize("artifact_type", sorted(_sample_artifacts().keys()))
def test_export_all_artifact_types_in_md_docx_and_csv(artifact_type: str) -> None:
    title, content = _sample_artifacts()[artifact_type]
    artifact_id = uuid4()

    md = render_artifact_export(
        artifact_type,
        title,
        content,
        fmt=EXPORT_FORMAT_MD,
        artifact_id=artifact_id,
        created_at=CREATED_AT,
    )
    md_text = md.content.decode("utf-8")
    assert f"# {title}" in md_text
    assert artifact_type in md_text
    assert str(artifact_id) in md_text
    assert md.media_type.startswith("text/markdown")
    assert "filename*=" in md.content_disposition

    docx = render_artifact_export(
        artifact_type,
        title,
        content,
        fmt=EXPORT_FORMAT_DOCX,
        artifact_id=artifact_id,
        created_at=CREATED_AT,
    )
    assert docx.media_type == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    with zipfile.ZipFile(io.BytesIO(docx.content), "r") as zf:
        names = set(zf.namelist())
        assert {
            "[Content_Types].xml",
            "_rels/.rels",
            "word/_rels/document.xml.rels",
            "word/styles.xml",
            "word/document.xml",
        }.issubset(names)
        doc_xml = zf.read("word/document.xml").decode("utf-8")
        # Must parse as strictly valid XML (verifies escaping of &, <, >, CJK)
        ET.fromstring(doc_xml)
        assert title in doc_xml

    csv_export = render_artifact_export(
        artifact_type,
        title,
        content,
        fmt=EXPORT_FORMAT_CSV,
        artifact_id=artifact_id,
        created_at=CREATED_AT,
    )
    assert csv_export.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(csv_export.content.decode("utf-8-sig"))))
    assert len(rows) >= 2


def test_export_preserves_provenance_verbatim() -> None:
    title, content = _sample_artifacts()[ANALYSIS_FINDING]
    md = render_artifact_export(ANALYSIS_FINDING, title, content, fmt="md")
    text = md.content.decode("utf-8")
    assert RUN_ID in text
    assert "call-prov-1" in text
    assert "warehouse.query_sql" in text
    assert "SELECT platform, count(*) AS cnt FROM signups GROUP BY platform" in text

    docx = render_artifact_export(ANALYSIS_FINDING, title, content, fmt="docx")
    with zipfile.ZipFile(io.BytesIO(docx.content), "r") as zf:
        xml_text = zf.read("word/document.xml").decode("utf-8")
    assert RUN_ID in xml_text
    assert "call-prov-1" in xml_text
    assert "warehouse.query_sql" in xml_text


def test_export_rejects_unsupported_format() -> None:
    title, content = _sample_artifacts()[SUPPORT_HANDOFF]
    with pytest.raises(AgentHubError) as exc:
        render_artifact_export(SUPPORT_HANDOFF, title, content, fmt="pdf")
    assert exc.value.code == ARTIFACT_EXPORT_FORMAT_UNSUPPORTED
    assert exc.value.status_code == 422


def test_draft_incident_report_merges_timelines_chronologically() -> None:
    src1 = SourceArtifactRecord(
        id=uuid4(),
        type=INCIDENT_TIMELINE,
        title="Action",
        content={
            "incident_ref": "INC-100",
            "service": "checkout-api",
            "entries": [
                {
                    "at": "2026-03-14T21:20:00Z",
                    "kind": "ACTION",
                    "summary": "Rolled back to 5.4.1",
                    "detail": None,
                    "provenance": dict(PROVENANCE),
                }
            ],
        },
    )
    src2 = SourceArtifactRecord(
        id=uuid4(),
        type=INCIDENT_TIMELINE,
        title="Metric",
        content={
            "incident_ref": None,
            "service": "checkout-api",
            "entries": [
                {
                    "at": "2026-03-14T21:03:00Z",
                    "kind": "METRIC",
                    "summary": "http_5xx_rate spiked to 31%",
                    "detail": None,
                    "provenance": dict(PROVENANCE),
                }
            ],
        },
    )
    draft = build_report_draft(
        INCIDENT_REPORT,
        thread_title="Checkout Outage",
        sources=[src1, src2],
        turn_inputs=["Why is checkout 5xx spiking?"],
    )
    assert draft.type == INCIDENT_REPORT
    assert draft.evidence_count == 2
    assert set(draft.source_artifact_ids) == {src1.id, src2.id}
    assert draft.content["incident_ref"] == "INC-100"
    assert [e["at"] for e in draft.content["timeline"]] == [
        "2026-03-14T21:03:00Z",
        "2026-03-14T21:20:00Z",
    ]
    assert draft.content["actions_taken"] == ["[2026-03-14T21:20:00Z] Rolled back to 5.4.1"]
    assert draft.content["root_cause"] is None
    assert draft.warnings
    validate_artifact_content(INCIDENT_REPORT, draft.content)


def test_draft_analysis_finding_preserves_queries_and_flags_truncation() -> None:
    title, query = _sample_artifacts()[ANALYSIS_QUERY_RESULT]
    query["truncated"] = True
    src = SourceArtifactRecord(id=uuid4(), type=ANALYSIS_QUERY_RESULT, title=title, content=query)

    draft = build_report_draft(
        ANALYSIS_FINDING,
        thread_title="Platform Signups",
        sources=[src],
    )
    assert draft.type == ANALYSIS_FINDING
    assert draft.evidence_count == 1
    assert len(draft.content["queries"]) == 1
    assert draft.content["queries"][0]["provenance"]["tool_call_id"] == "call-prov-1"
    assert any("truncated" in w.lower() for w in draft.warnings)
    validate_artifact_content(ANALYSIS_FINDING, draft.content)


def test_draft_support_handoff_carries_references_and_turns() -> None:
    prior = SourceArtifactRecord(
        id=uuid4(),
        type=SUPPORT_HANDOFF,
        title="Prior Handoff",
        content=_sample_artifacts()[SUPPORT_HANDOFF][1],
    )
    draft = build_report_draft(
        SUPPORT_HANDOFF,
        thread_title="Refund Escalation",
        sources=[prior],
        turn_inputs=["Where is my refund for order ORD-1?"],
        run_outputs=["Dispatch is still unconfirmed."],
    )
    assert draft.content["customer_ref"] == "CUST-42"
    assert draft.content["case_ref"] == "CASE-99"
    assert draft.content["checked"]
    validate_artifact_content(SUPPORT_HANDOFF, draft.content)


def test_draft_paper_shortlist_deduplicates_and_ranks_by_citations() -> None:
    p1 = {
        "paper_id": "openalex:W1",
        "title": "Low citation paper",
        "authors": ["A"],
        "year": 2023,
        "citation_count": 5,
        "provenance": dict(PROVENANCE),
    }
    p2 = {
        "paper_id": "openalex:W2",
        "title": "High citation paper",
        "authors": ["B"],
        "year": 2024,
        "citation_count": 120,
        "provenance": dict(PROVENANCE),
    }
    p3 = {
        "paper_id": "openalex:W3",
        "title": "Unknown citation paper",
        "authors": ["C"],
        "year": 2025,
        "citation_count": None,
        "provenance": dict(PROVENANCE),
    }
    s1 = SourceArtifactRecord(
        id=uuid4(),
        type=PAPER_SEARCH,
        title="Search 1",
        content={"query": "q1", "source": "openalex", "papers": [p1, p3]},
    )
    s2 = SourceArtifactRecord(
        id=uuid4(),
        type=PAPER_SEARCH,
        title="Search 2",
        content={"query": "q2", "source": "openalex", "papers": [p2, p1]},
    )
    draft = build_report_draft(
        PAPER_SHORTLIST,
        thread_title="Routing Survey",
        sources=[s1, s2],
    )
    ids = [p["paper_id"] for p in draft.content["papers"]]
    assert ids == ["openalex:W2", "openalex:W1", "openalex:W3"]
    assert draft.evidence_count == 3
    validate_artifact_content(PAPER_SHORTLIST, draft.content)


def test_draft_rejects_non_draftable_type() -> None:
    with pytest.raises(AgentHubError) as exc:
        build_report_draft(INCIDENT_TIMELINE, thread_title="x", sources=[])
    assert exc.value.code == ARTIFACT_DRAFT_TYPE_UNSUPPORTED
    assert exc.value.status_code == 422


def test_artifact_export_and_draft_http_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_id = uuid4()
    thread_id = uuid4()
    artifact_id = uuid4()

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(artifacts_routes.router)

    fake_ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="req-test-1",
                trace_id="trace-test-1",
                user_id=str(uuid4()),
            ),
            organization_id=str(uuid4()),
            org_role="ORG_ADMIN",
        ),
        workspace_id=str(workspace_id),
        workspace_role="WORKSPACE_DEVELOPER",
        permissions=frozenset({"workspace:read", "agent:run"}),
    )
    app.dependency_overrides[artifacts_routes.get_agent_run_workspace_context] = lambda: fake_ctx

    title, content = _sample_artifacts()[INCIDENT_REPORT]
    fake_service = AsyncMock()
    fake_service.export = AsyncMock(
        side_effect=lambda _ctx, _aid, *, fmt: render_artifact_export(
            INCIDENT_REPORT, title, content, fmt=fmt, artifact_id=artifact_id, created_at=CREATED_AT
        )
    )
    fake_service.draft_report = AsyncMock(
        side_effect=lambda _ctx, _tid, *, target_type: build_report_draft(
            target_type, thread_title="Outage", sources=[]
        )
    )
    monkeypatch.setattr(artifacts_routes, "_service", lambda _req: fake_service)

    client = TestClient(app)

    res_md = client.get(
        f"/api/v1/workspaces/{workspace_id}/artifacts/{artifact_id}/export?format=md"
    )
    assert res_md.status_code == 200
    assert "no-store" in res_md.headers["cache-control"]
    assert res_md.headers["content-type"].startswith("text/markdown")
    assert res_md.headers["x-content-type-options"] == "nosniff"
    assert "INC-2026-091" in res_md.text

    res_docx = client.get(
        f"/api/v1/workspaces/{workspace_id}/artifacts/{artifact_id}/export?format=docx"
    )
    assert res_docx.status_code == 200
    assert zipfile.is_zipfile(io.BytesIO(res_docx.content))

    res_bad_fmt = client.get(
        f"/api/v1/workspaces/{workspace_id}/artifacts/{artifact_id}/export?format=pdf"
    )
    assert res_bad_fmt.status_code == 422
    assert res_bad_fmt.json()["error"]["code"] == ARTIFACT_EXPORT_FORMAT_UNSUPPORTED

    res_draft = client.post(
        f"/api/v1/workspaces/{workspace_id}/threads/{thread_id}/artifacts/draft",
        json={"type": INCIDENT_REPORT},
    )
    assert res_draft.status_code == 200
    assert "no-store" in res_draft.headers["cache-control"]
    body = res_draft.json()
    assert body["type"] == INCIDENT_REPORT
    assert body["content"]["summary"]
    assert isinstance(body["warnings"], list)

    res_bad_draft = client.post(
        f"/api/v1/workspaces/{workspace_id}/threads/{thread_id}/artifacts/draft",
        json={"type": PAPER_SEARCH},
    )
    assert res_bad_draft.status_code == 422
    assert res_bad_draft.json()["error"]["code"] == ARTIFACT_DRAFT_TYPE_UNSUPPORTED


def _developer(workspace: UUID, user: UUID) -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="req", trace_id="trace", user_id=str(user)),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
        workspace_id=str(workspace),
        permissions=DEVELOPER_PERMISSIONS,
    )


@pytest.mark.asyncio
async def test_handoff_latest_output_is_independent_of_first_50_inputs() -> None:
    thread = uuid4()
    factory = MagicMock()
    session = AsyncMock()
    factory.return_value.__aenter__.return_value = session
    session.scalar.side_effect = [MagicMock(title="Support"), "response-51"]
    session.scalars.side_effect = [[], [f"question-{i}" for i in range(1, 51)]]
    draft = await ArtifactService(factory).draft_report(
        _developer(uuid4(), uuid4()), thread, target_type=SUPPORT_HANDOFF
    )
    assert draft.content["problem"] == "question-1"
    assert "response-51" in draft.content["findings"][0]
    query = session.scalar.await_args.args[0]
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "ORDER BY thread_turns.sequence DESC" in sql
    assert "thread_turns.agent_run_id = agent_runs.id" in sql
    assert "agent_runs.thread_turn_id = thread_turns.id" in sql
    for table in ("agent_runs", "thread_turns"):
        assert f"{table}.workspace_id =" in sql and f"{table}.thread_id =" in sql


@pytest.mark.parametrize("recorded", [False, True])
def test_artifact_downgrade_preserves_only_metadata(monkeypatch, recorded) -> None:
    workspace, thread, user = uuid4(), uuid4(), uuid4()
    context = _developer(workspace, user)
    artifact = Artifact(
        id=uuid4(),
        workspace_id=workspace,
        thread_id=thread,
        run_id=uuid4() if recorded else None,
        created_by=user,
        created_at=CREATED_AT,
        updated_at=CREATED_AT,
        type=SUPPORT_HANDOFF,
        title="PRIVATE_FIRST",
        content={**_sample_artifacts()[SUPPORT_HANDOFF][1], "findings": ["PRIVATE_LAST"]},
    )
    factory = MagicMock()
    session = AsyncMock()
    factory.return_value.__aenter__.return_value = session
    service = ArtifactService(factory)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(artifacts_routes.router)
    app.dependency_overrides[artifacts_routes.get_agent_run_workspace_context] = lambda: context
    monkeypatch.setattr(artifacts_routes, "_service", lambda request: service)
    root = f"/api/v1/workspaces/{workspace}"
    detail = f"{root}/artifacts/{artifact.id}"
    listing = f"{root}/threads/{thread}/artifacts"
    with TestClient(app) as client:
        session.scalar.return_value = artifact
        assert client.get(detail).json()["title"] == "PRIVATE_FIRST"
        assert "PRIVATE_LAST" in client.get(f"{detail}/export?format=md").text

        context = context.model_copy(update={"permissions": VIEWER_PERMISSIONS})
        session.scalar.side_effect = [artifact, thread]
        session.scalars.return_value = [artifact]
        one = client.get(detail)
        many = client.get(listing)
        assert one.status_code == many.status_code == 200
        assert many.json() == [one.json()]
        assert one.json()["id"] == str(artifact.id)
        assert one.json()["title"] == "" and one.json()["content"] == {}
        for response in (one, many):
            assert "no-store" in response.headers["cache-control"]
            assert "PRIVATE_" not in response.text
        for call in (session.scalar.await_args_list[-2], session.scalars.await_args):
            sql = str(call.args[0].compile(dialect=postgresql.dialect()))
            assert "artifacts.title" not in sql and "artifacts.content" not in sql
        assert artifact.title == "PRIVATE_FIRST" and artifact.content["findings"]

        factory.reset_mock()
        for fmt in ("csv", "docx", "md", "MD"):
            denied = client.get(f"{detail}/export?format={fmt}")
            assert denied.status_code == 403
            assert "content-disposition" not in denied.headers
            assert b"PRIVATE_" not in denied.content
        for kind in (SUPPORT_HANDOFF, ANALYSIS_FINDING, INCIDENT_REPORT, PAPER_SHORTLIST):
            denied = client.post(f"{listing}/draft", json={"type": kind})
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "FORBIDDEN"
        factory.assert_not_called()
