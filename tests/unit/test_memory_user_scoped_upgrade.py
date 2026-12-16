"""Unit tests for user-scoped memory, secret guardrails, conflict superseding, and manual API."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.app import create_app
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.core.semantic_scoring import SemanticTextScorer
from packages.memory.admission import contains_secret
from packages.memory.contracts import MemoryCandidate
from packages.memory.service import MemoryAdminService
from packages.memory.store import _detect_conflicting_ids, normalize_candidate

_MEMORIES_PATH = "/api/v1/workspaces/{workspace_id}/agents/{agent_id}/memories"


class _FakeEmbedder:
    def __init__(self, vectors: dict[str, tuple[float, ...]]) -> None:
        self._vectors = vectors

    def embed_query(self, text: str) -> tuple[float, ...]:
        return self._vectors.get(text, (0.0, 0.0, 1.0))

    def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        return tuple(self._vectors.get(t, (0.0, 0.0, 1.0)) for t in texts)


def _ctx(*, user_id: str | None = None, perms: set[str] | None = None) -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="req-mem-1",
                trace_id="trace-mem-1",
                user_id=user_id,
            ),
            organization_id=str(uuid4()),
            org_role="ORG_MEMBER",
        ),
        workspace_id=str(uuid4()),
        workspace_role="WORKSPACE_DEVELOPER",
        permissions=frozenset(perms if perms is not None else {"agent_run"}),
    )


@pytest.mark.parametrize(
    "secret_text",
    [
        "My OpenAI key is sk-proj-1234567890abcdef123456",
        "Use password: supersecretvalue123 for staging",
        "我的数据库密码是 abc123456",
        "Bearer token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature12345",
        "-----BEGIN PRIVATE KEY----- MIIEvgIBADAN",
    ],
)
def test_normalize_candidate_rejects_secrets_in_private_memories(secret_text: str) -> None:
    assert contains_secret(secret_text) is True
    assert normalize_candidate(MemoryCandidate(content=secret_text, kind="FACT")) is None


def test_normalize_candidate_accepts_clean_user_preference() -> None:
    cand = normalize_candidate(
        MemoryCandidate(
            content="Prefer concise bullet-point answers in Chinese.",
            kind="PREFERENCE",
        )
    )
    assert cand is not None
    assert cand.kind == "PREFERENCE"


def test_conflict_detection_via_semantic_similarity() -> None:
    old_pref = SimpleNamespace(
        id=uuid4(),
        content="Prefer Python code examples by default.",
    )
    unrelated = SimpleNamespace(
        id=uuid4(),
        content="Respond in Chinese with short bullet points.",
    )
    new_pref = "Prefer TypeScript code examples by default."
    embedder = _FakeEmbedder(
        {
            new_pref: (0.95, 0.31, 0.0),
            old_pref.content: (0.98, 0.20, 0.0),  # high cosine > 0.98
            unrelated.content: (0.0, 0.0, 1.0),  # orthogonal = 0.0
        }
    )
    scorer = SemanticTextScorer(embedder)
    conflicts = _detect_conflicting_ids(new_pref, [old_pref, unrelated], semantic_scorer=scorer)
    assert conflicts == [old_pref.id]


def test_conflict_detection_via_lexical_replacement_cue_without_embedder() -> None:
    old_pref = SimpleNamespace(
        id=uuid4(),
        content="Default deployment region is us-east-1 for staging pipelines.",
    )
    unrelated = SimpleNamespace(
        id=uuid4(),
        content="Use concise bullet lists for incident summaries.",
    )
    new_pref = "Switch to eu-west-1 instead of us-east-1 for staging pipelines."
    conflicts = _detect_conflicting_ids(new_pref, [old_pref, unrelated], semantic_scorer=None)
    assert conflicts == [old_pref.id]


def test_manual_create_route_registered_and_no_delete_route() -> None:
    paths = create_app(Settings(testing=True)).openapi()["paths"]
    assert "get" in paths[_MEMORIES_PATH]
    assert "post" in paths[_MEMORIES_PATH]
    assert "delete" not in paths[_MEMORIES_PATH]


@pytest.mark.asyncio
async def test_manual_create_rejects_secrets_and_past_expiry() -> None:
    service = MemoryAdminService()
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=uuid4())  # agent exists
    ctx = _ctx(user_id=str(uuid4()))

    with pytest.raises(AgentHubError) as secret_exc:
        await service.create(
            session,
            ctx,
            agent_id=uuid4(),
            content="Always use api_key sk-proj-1234567890abcdef123456",
            kind="FACT",
        )
    assert secret_exc.value.code == "MEMORY_SECRET_REJECTED"
    assert secret_exc.value.status_code == 422

    with pytest.raises(AgentHubError) as expiry_exc:
        await service.create(
            session,
            ctx,
            agent_id=uuid4(),
            content="Prefer concise summaries for weekly reports.",
            kind="PREFERENCE",
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
    assert expiry_exc.value.code == "VALIDATION_ERROR"
    assert expiry_exc.value.status_code == 422


@pytest.mark.asyncio
async def test_memory_admin_requires_user_identity() -> None:
    service = MemoryAdminService()
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=uuid4())
    ctx = _ctx(user_id=None)

    with pytest.raises(AgentHubError) as exc:
        await service.list_for_agent(session, ctx, agent_id=uuid4())
    assert exc.value.status_code == 403


def test_production_composition_wires_dense_embedder_into_memory_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps import agent_run_composition

    sentinel_dense = _FakeEmbedder({})
    fake_components = SimpleNamespace(
        dense=sentinel_dense,
        sparse=object(),
        reranker=object(),
        index=object(),
    )
    monkeypatch.setattr(
        agent_run_composition, "production_retrieval_components", lambda _settings: fake_components
    )
    monkeypatch.setattr(
        agent_run_composition, "onyx_section_selector_from_settings", lambda _settings: None
    )
    service = agent_run_composition.build_agent_run_service(
        Settings(testing=True),
        AsyncMock(),
        memory_writer=AsyncMock(),
    )
    assert getattr(service.memory_selector, "_semantic_scorer", None) is not None
