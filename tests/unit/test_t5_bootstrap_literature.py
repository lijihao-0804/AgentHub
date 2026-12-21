"""Run the bootstrap CLI with real import validation and no database or network."""

import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from apps.literature_mcp.server import TOOLS
from packages.agent_runtime.models import Tool, ToolRevision
from packages.mcp.client import McpDiscoveryOutcome, _normalize_tool
from packages.mcp.service import McpConnectionService
from scripts import bootstrap_local_mcp as bootstrap

WRITES = {"save_paper_to_library", "ingest_paper_to_rag", "download_paper_pdf"}
LITERATURE = next(s for s in bootstrap.LOCAL_MCP_CATALOG if s.connection_name == "literature-mcp")


@pytest.fixture
def local_import(monkeypatch):
    connection = {"name": LITERATURE.connection_name, "id": uuid4(), "enabled": True}
    workspace = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    member = SimpleNamespace(user_id=uuid4())
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.side_effect = [workspace, member, None]
    session.execute.return_value = Mock()
    session.execute.return_value.first.return_value = ("stable", 1, None)
    revisions = {}

    def add(row):
        if isinstance(row, Tool):
            row.id = uuid4()
        elif isinstance(row, ToolRevision):
            revisions[row.spec["mcp"]["tool_name"]] = row

    session.add = Mock(side_effect=add)
    discovery = McpDiscoveryOutcome(
        tuple(_normalize_tool(tool, max_schema_bytes=65536)[0] for tool in TOOLS)
    )
    adapter = SimpleNamespace(discover_tools=AsyncMock(return_value=discovery))
    service = McpConnectionService(adapter=adapter)
    monkeypatch.setattr(service, "list_connections", AsyncMock(return_value=[connection]))
    monkeypatch.setattr(service, "_outbound", AsyncMock(return_value=(object(), None)))
    monkeypatch.setattr(service, "_admit_remote", AsyncMock())
    monkeypatch.setattr(bootstrap, "McpConnectionService", lambda **kwargs: service)
    monkeypatch.setattr(bootstrap, "get_settings", lambda: SimpleNamespace(database_url="unused"))
    monkeypatch.setattr(bootstrap, "create_database", lambda _: (AsyncMock(), lambda: session))
    monkeypatch.setattr(bootstrap, "seed_support_customers", AsyncMock(return_value={}))
    monkeypatch.setattr(bootstrap, "LOCAL_MCP_CATALOG", (LITERATURE,))
    monkeypatch.setattr(sys, "argv", ["bootstrap_local_mcp"])
    return SimpleNamespace(
        session=session,
        revisions=revisions,
        connection=connection,
        adapter=adapter,
        workspace=workspace,
        member=member,
    )


def test_real_import_of_literature_catalog(local_import):
    assert bootstrap.main() == 0
    assert set(local_import.revisions) == {t.remote_name for t in LITERATURE.tools}
    writes = {
        name: rev.spec
        for name, rev in local_import.revisions.items()
        if rev.spec["effect"] == "WRITE"
    }
    assert set(writes) == WRITES
    for name, spec in writes.items():
        assert spec["identity"] == f"lit_{name}"
        assert (spec["risk_level"], spec["approval_policy"]) == ("HIGH", "ALWAYS")
        assert spec["mcp"]["connection_id"] == str(local_import.connection["id"])
    assert local_import.session.commit.await_count == len(LITERATURE.tools)


@pytest.mark.parametrize("name", sorted(WRITES))
def test_missing_remote_tool_fails_bootstrap(local_import, name, capsys):
    discover = local_import.adapter.discover_tools
    discover.return_value = McpDiscoveryOutcome(
        tuple(tool for tool in discover.return_value.tools if tool.name != name)
    )
    assert bootstrap.main() != 0
    assert name not in local_import.revisions
    report = capsys.readouterr().out
    assert "MCP_TOOL_NOT_FOUND" in report and f"lit_{name}" in report


@pytest.mark.parametrize("change", [{"risk_level": "LOW"}, {"approval_policy": "NEVER"}])
def test_import_governance_failure_is_nonzero(local_import, monkeypatch, change, capsys):
    target = next(t for t in LITERATURE.tools if t.remote_name == "save_paper_to_library")
    monkeypatch.setattr(
        bootstrap, "LOCAL_MCP_CATALOG", (replace(LITERATURE, tools=(replace(target, **change),)),)
    )
    assert bootstrap.main() != 0
    assert not local_import.revisions
    assert target.local_identity in capsys.readouterr().out


@pytest.mark.parametrize("drift", [False, True])
def test_duplicate_import_verifies_real_nested_binding(local_import, monkeypatch, drift):
    target = next(t for t in LITERATURE.tools if t.remote_name == "ingest_paper_to_rag")
    monkeypatch.setattr(bootstrap, "LOCAL_MCP_CATALOG", (replace(LITERATURE, tools=(target,)),))
    assert bootstrap.main() == 0
    revision = local_import.revisions[target.remote_name]
    if drift:
        revision.spec["risk_level"] = "LOW"
    session = local_import.session
    session.scalar.side_effect = [
        local_import.workspace,
        local_import.member,
        None,
        Tool(id=revision.tool_id, enabled=True),
        revision,
    ]
    session.flush.side_effect = IntegrityError("duplicate", {}, Exception())
    assert bootstrap.main() == int(drift)
    session.rollback.assert_awaited_once()
    assert session.commit.await_count == 1


def test_disabled_connection_is_not_silently_skipped(local_import):
    local_import.connection["enabled"] = False
    assert bootstrap.main() != 0
    local_import.adapter.discover_tools.assert_not_awaited()


@pytest.mark.parametrize("composition", ["$ref", "allOf"])
def test_composed_discovery_schema_passes_real_import(local_import, monkeypatch, composition):
    from jsonschema import Draft202012Validator

    target = next(t for t in LITERATURE.tools if t.remote_name == "ingest_paper_to_rag")
    monkeypatch.setattr(bootstrap, "LOCAL_MCP_CATALOG", (replace(LITERATURE, tools=(target,)),))
    discover = local_import.adapter.discover_tools
    remote = next(t for t in discover.return_value.tools if t.name == target.remote_name)
    schema = (
        {"$defs": {"args": remote.input_schema}, "$ref": "#/$defs/args"}
        if composition == "$ref"
        else {"allOf": [remote.input_schema]}
    )
    discover.return_value = McpDiscoveryOutcome((replace(remote, input_schema=schema),))
    assert bootstrap.main() == 0
    spec = local_import.revisions[target.remote_name].spec
    validator = Draft202012Validator(spec["input_schema"])
    assert validator.is_valid({"paper_id": "W1"})
    assert not validator.is_valid({"paper_id": "W1", "extra": True})


def test_connection_changed_is_not_a_duplicate_import(local_import, monkeypatch, capsys):
    target = next(t for t in LITERATURE.tools if t.remote_name == "download_paper_pdf")
    monkeypatch.setattr(bootstrap, "LOCAL_MCP_CATALOG", (replace(LITERATURE, tools=(target,)),))
    local_import.session.execute.return_value.first.side_effect = [("before",), ("after",)]
    assert bootstrap.main() != 0
    assert "MCP_IMPORT_CONFLICT" in capsys.readouterr().out
    local_import.session.commit.assert_not_awaited()


def test_missing_required_identity_even_without_reported_failure(local_import, monkeypatch, capsys):
    summary = {
        "imported_tools": {
            LITERATURE.connection_name: [
                t.local_identity
                for t in LITERATURE.tools
                if t.remote_name != "save_paper_to_library"
            ]
        },
        "verified_tools": {},
        "failed_tools": {},
        "governance_drift": {},
    }
    monkeypatch.setattr(bootstrap, "bootstrap_workspace", AsyncMock(return_value=summary))
    assert bootstrap.main() != 0
    assert "lit_save_paper_to_library" in capsys.readouterr().out
