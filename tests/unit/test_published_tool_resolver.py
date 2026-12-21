from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as real_canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools import runtime as runtime_module
from packages.tools.runtime import PublishedToolResolver


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, version, revisions):
        self.version = version
        self.revisions = revisions
        self.scalar_calls = 0
        self.execute_calls = 0
        self.statements = []

    async def scalar(self, _statement):
        self.scalar_calls += 1
        return self.version

    async def execute(self, statement):
        self.execute_calls += 1
        self.statements.append(statement)
        return _Result(self.revisions)


def _spec(identity: str) -> dict[str, object]:
    return {
        "kind": "builtin",
        "identity": identity,
        "description": f"{identity} description",
        "input_schema": {"type": "object"},
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
    }


def _version(workspace_id, version_id, entries, resolved_spec_hash):
    return SimpleNamespace(
        id=version_id,
        workspace_id=workspace_id,
        resolved_spec={
            "retrieval": {
                "knowledge_binding_mode": "PINNED",
                "knowledge_snapshots": [],
            },
            "tools": entries,
        },
        resolved_spec_hash=resolved_spec_hash,
    )


@pytest.fixture(autouse=True)
def clear_published_tool_cache():
    with runtime_module._published_tool_cache_lock:
        runtime_module._published_tool_cache.clear()
    yield
    with runtime_module._published_tool_cache_lock:
        runtime_module._published_tool_cache.clear()


@pytest.mark.asyncio
async def test_list_definitions_batches_revisions_preserves_order_and_reuses_cache(monkeypatch):
    workspace_id = uuid4()
    version_id = uuid4()
    first_id = uuid4()
    second_id = uuid4()
    first_spec = _spec("first")
    second_spec = _spec("second")
    first_hash = real_canonical_json_hash(first_spec)
    second_hash = real_canonical_json_hash(second_spec)
    entries = [
        {"tool_revision_id": str(second_id), "tool_spec_hash": second_hash},
        {"tool_revision_id": str(first_id), "tool_spec_hash": first_hash},
        {"tool_revision_id": str(second_id), "tool_spec_hash": second_hash},
    ]
    resolved_spec = {
        "retrieval": {"knowledge_binding_mode": "PINNED", "knowledge_snapshots": []},
        "tools": entries,
    }
    version = _version(
        workspace_id,
        version_id,
        entries,
        real_canonical_json_hash(resolved_spec),
    )
    session = _Session(
        version,
        [
            SimpleNamespace(id=first_id, spec=first_spec, spec_hash=first_hash),
            SimpleNamespace(id=second_id, spec=second_spec, spec_hash=second_hash),
        ],
    )
    hash_calls = []
    monkeypatch.setattr(
        runtime_module,
        "canonical_json_hash",
        lambda value: hash_calls.append(value) or real_canonical_json_hash(value),
    )
    resolver = PublishedToolResolver(session)

    definitions = await resolver.list_definitions(
        workspace_id=workspace_id,
        agent_version_id=version_id,
    )

    assert [definition.identity for definition in definitions] == ["second", "first"]
    assert [definition.revision_id for definition in definitions] == [second_id, first_id]
    assert session.scalar_calls == 1
    assert session.execute_calls == 1
    assert "tool_revisions.workspace_id" in str(session.statements[0])
    assert len(hash_calls) == 3

    cached = await resolver.list_definitions(
        workspace_id=workspace_id,
        agent_version_id=version_id,
    )
    assert cached == definitions
    assert session.scalar_calls == 2
    assert session.execute_calls == 1
    assert len(hash_calls) == 4

    resolved = await resolver.resolve(
        workspace_id=workspace_id,
        agent_version_id=version_id,
        tool_identity="first",
    )
    assert resolved == definitions[1]
    assert session.scalar_calls == 3
    assert session.execute_calls == 1
    assert len(hash_calls) == 5

    definitions[1].input_schema.clear()
    resolved.input_schema.clear()
    for snapshot in ("a", "b"):
        selected = await resolver.resolve(
            workspace_id=workspace_id,
            agent_version_id=version_id,
            tool_identity="first",
            effective_snapshot_refs=({"snapshot_id": snapshot, "snapshot_hash": "hash"},),
            effective_wiki_publications=(),
        )
        assert selected.input_schema == {"type": "object", "additionalProperties": False}
        assert selected.retrieval_config["knowledge_snapshot_ids"] == [snapshot]
    assert session.scalar_calls == 5
    assert session.execute_calls == 1
    with pytest.raises(AgentHubError, match="invalid"):
        await resolver.resolve(
            workspace_id=workspace_id,
            agent_version_id=version_id,
            tool_identity="first",
            effective_wiki_publications=({},),
        )


@pytest.mark.asyncio
async def test_cold_run_resolution_batches_and_keeps_legacy_policy_out_of_publication():
    workspace, version_id = uuid4(), uuid4()
    entries, revisions = [], []
    for name in ("one", "two", "legacy"):
        spec = _spec(name)
        if name == "legacy":
            spec.update(effect="WRITE", risk_level="HIGH")
        digest = real_canonical_json_hash(spec)
        revision_id = uuid4()
        entries.append({"tool_revision_id": str(revision_id), "tool_spec_hash": digest})
        revisions.append(SimpleNamespace(id=revision_id, spec=spec, spec_hash=digest))
    version = _version(workspace, version_id, entries, "")
    version.resolved_spec_hash = real_canonical_json_hash(version.resolved_spec)
    session = _Session(version, revisions)
    resolver = PublishedToolResolver(session)
    for name in ("legacy", "two"):
        result = await resolver.resolve(
            workspace_id=workspace,
            agent_version_id=version_id,
            tool_identity=name,
            effective_snapshot_refs=(),
            effective_wiki_publications=(),
        )
        assert result.identity == name
    assert session.execute_calls == 1 and session.scalar_calls == 2
    with pytest.raises(AgentHubError) as exc:
        await resolver.list_definitions(workspace_id=workspace, agent_version_id=version_id)
    assert exc.value.code == "TOOL_REVISION_INVALID"


@pytest.mark.asyncio
async def test_cache_is_workspace_scoped_and_missing_revision_keeps_error_semantics():
    version_id = uuid4()
    first_workspace_id = uuid4()
    second_workspace_id = uuid4()
    revision_id = uuid4()
    spec = _spec("scoped")
    spec_hash = real_canonical_json_hash(spec)
    entries = [{"tool_revision_id": str(revision_id), "tool_spec_hash": spec_hash}]

    def make_version(workspace_id):
        resolved_spec = {
            "retrieval": {"knowledge_binding_mode": "PINNED", "knowledge_snapshots": []},
            "tools": entries,
        }
        return _version(
            workspace_id,
            version_id,
            entries,
            real_canonical_json_hash(resolved_spec),
        )

    first_session = _Session(
        make_version(first_workspace_id),
        [SimpleNamespace(id=revision_id, spec=spec, spec_hash=spec_hash)],
    )
    second_session = _Session(
        make_version(second_workspace_id),
        [SimpleNamespace(id=revision_id, spec=spec, spec_hash=spec_hash)],
    )

    await PublishedToolResolver(first_session).list_definitions(
        workspace_id=first_workspace_id,
        agent_version_id=version_id,
    )
    await PublishedToolResolver(second_session).list_definitions(
        workspace_id=second_workspace_id,
        agent_version_id=version_id,
    )
    assert first_session.execute_calls == 1
    assert second_session.execute_calls == 1

    with runtime_module._published_tool_cache_lock:
        runtime_module._published_tool_cache.clear()
    broken_session = _Session(make_version(first_workspace_id), [])
    with pytest.raises(AgentHubError) as error:
        await PublishedToolResolver(broken_session).list_definitions(
            workspace_id=first_workspace_id,
            agent_version_id=version_id,
        )
    assert error.value.code == "TOOL_REVISION_INTEGRITY_ERROR"
