from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane import auth
from packages.control_plane.models import AuthSession, User
from packages.core.auth.security import PasswordService
from packages.core.config.settings import Settings


def test_missing_hash_never_authenticates():
    assert not PasswordService().verify(None, "agenthub-invalid-login")


@pytest.mark.asyncio
async def test_signing_failure_does_not_commit_rotation(monkeypatch):
    service = auth.build_auth_service(Settings(testing=True, _env_file=None))
    session = AsyncMock(spec=AsyncSession)
    current = AuthSession(
        id=uuid4(),
        user_id=uuid4(),
        family_id=uuid4(),
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    session.execute.return_value = Mock(scalar_one_or_none=lambda: current)
    session.get.return_value = User(id=current.user_id, is_active=True)
    monkeypatch.setattr(auth, "issue_access_token", Mock(side_effect=RuntimeError("signing")))
    with pytest.raises(RuntimeError, match="signing"):
        await service.refresh(session, refresh_token="synthetic", request_id="rotate")
    session.commit.assert_not_awaited()
    session.add.assert_not_called()
    assert current.used_at is current.rotated_at is None


@pytest.mark.asyncio
async def test_register_commit_failure_is_not_duplicate_email():
    service = auth.build_auth_service(Settings(testing=True, _env_file=None))
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = Mock(scalar_one_or_none=lambda: None)
    session.add.side_effect = lambda row: setattr(row, "id", uuid4())
    session.commit.side_effect = IntegrityError("audit", {}, ValueError())
    with pytest.raises(IntegrityError):
        await service.register(
            session, email="a@example.test", password="synthetic-password", request_id="register"
        )
    session.rollback.assert_awaited_once()


def test_metrics_survive_exporter_startup_failure(monkeypatch, caplog):
    from packages.observability import instrumentation, telemetry

    monkeypatch.setattr(
        telemetry, "BatchSpanProcessor", Mock(side_effect=RuntimeError("private-marker"))
    )
    runtime = instrumentation.configured_telemetry(
        SimpleNamespace(prometheus_enabled=True, otlp_traces_endpoint="https://collector.invalid")
    )
    assert runtime is not None
    try:
        assert runtime.tracer is None
        assert b"agenthub_operations_total" in runtime.scrape()
        assert "private-marker" not in caplog.text
    finally:
        runtime.close()
