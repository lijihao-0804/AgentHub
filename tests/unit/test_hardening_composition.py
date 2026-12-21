"""Exercise the actual ASGI registration and prepared gateway dispatch seams."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.app import create_app
from packages.approvals.receipt_connector import WorkspaceReceiptConnector
from packages.core.config.settings import Settings
from packages.model_gateway.gateway import SessionScopedModelGenerator


def test_real_lifespan_installs_explicit_receipt_queries_and_metrics():
    workspace = uuid4()
    settings = Settings(
        _env_file=None,
        testing=True,
        receipt_endpoints={workspace: "https://receipt.example.com"},
        prometheus_enabled=True,
        prometheus_bearer_token="synthetic-scrape-token",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert isinstance(app.state.receipt_connector, WorkspaceReceiptConnector)
        assert client.get("/metrics").status_code in (401, 403, 404)
        response = client.get(
            "/metrics", headers={"Authorization": "Bearer synthetic-scrape-token"}
        )
        assert response.status_code == 200
        assert (
            "agenthub_operations" in response.text and "synthetic-scrape-token" not in response.text
        )
    disabled = create_app(Settings(_env_file=None, testing=True))
    with TestClient(disabled) as client:
        assert disabled.state.receipt_connector is None
        assert client.get("/metrics").status_code == 404


@pytest.mark.asyncio
async def test_selector_receipt_opens_only_after_credential_session_closed():
    from contextlib import asynccontextmanager

    active = False

    @asynccontextmanager
    async def session():
        nonlocal active
        active = True
        try:
            yield object()
        finally:
            active = False

    async def generate(context, plan, request, *, before_provider_attempt):
        assert not active
        await before_provider_attempt()
        return "ok"

    prepared = SimpleNamespace(generate_resolved=generate)
    gateway = SimpleNamespace(prepare_resolved=AsyncMock(return_value=prepared))
    generator = SessionScopedModelGenerator(session, lambda _: gateway)
    callback = AsyncMock()
    assert (
        await generator.generate_resolved(None, None, None, before_provider_attempt=callback)
        == "ok"
    )
    gateway.prepare_resolved.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        await generator.generate_resolved(None, None, None, before_provider_attempt=callback)
    callback.assert_awaited_once()
