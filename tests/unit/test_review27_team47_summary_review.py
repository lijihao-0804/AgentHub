"""Exact review scope and revocation, using only synthetic identity rows."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql

from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.core.errors.exceptions import AgentHubError
from packages.threads.summary_review_service import SummaryReviewService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,expected",
    [
        ("workspace_id", 404),
        ("thread_id", 404),
        ("review_id", 404),
        ("revision", 404),
        ("outside_actor", 404),
        ("former_reviewer", 403),
        ("viewer", 403),
    ],
)
async def test_restore_hides_scope_before_loading_sources(case, expected):
    workspace, thread, review, actor = (uuid4() for _ in range(4))
    key = dict(
        workspace_id=workspace, thread_id=thread, review_id=review, actor_id=actor, revision=1
    )
    if case == "revision":
        key["revision"] = 2
    elif case in {"workspace_id", "thread_id", "review_id"}:
        key[case] = uuid4()
    elif case in {"outside_actor", "viewer"}:
        key["actor_id"] = uuid4()

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TABLE summary_review_records "
                "(id, workspace_id, thread_id, revision, reviewed_by)"
            )
            db.exec_driver_sql(
                "INSERT INTO summary_review_records VALUES (?, ?, ?, 1, ?)",
                (review.hex, workspace.hex, thread.hex, actor.hex),
            )
            session = MagicMock()
            workspace_row = SimpleNamespace(organization_id=uuid4())
            session.get = AsyncMock(return_value=None if case == "workspace_id" else workspace_row)
            session.scalars = AsyncMock()
            session.execute = AsyncMock()

            async def scalar(statement):
                entity = statement.column_descriptions[0]["entity"]
                sql = str(statement.compile(dialect=postgresql.dialect()))
                if entity is OrganizationMembership:
                    assert "FOR SHARE" in sql
                    return None if case == "outside_actor" else SimpleNamespace(role="MEMBER")
                if entity is WorkspaceMembership:
                    assert "FOR SHARE" in sql
                    return SimpleNamespace(role="VIEWER") if case == "viewer" else None
                assert "FOR UPDATE" not in sql and "FOR SHARE" not in sql
                assert list(statement.selected_columns.keys()) == ["id"]
                return db.scalar(statement)

            session.scalar = AsyncMock(side_effect=scalar)

            @asynccontextmanager
            async def factory():
                yield session

            service = SummaryReviewService(factory)
            with pytest.raises(AgentHubError) as error:
                await service.restore_review(**key)
            assert error.value.status_code == expected
            assert error.value.code == (
                "SUMMARY_REVIEW_NOT_FOUND"
                if expected == 404
                else "SUMMARY_REVIEW_PERMISSION_REVOKED"
            )
            session.scalars.assert_not_awaited()
            session.execute.assert_awaited_once()
            assert "REPEATABLE READ" in str(session.execute.await_args.args[0])
    finally:
        engine.dispose()
