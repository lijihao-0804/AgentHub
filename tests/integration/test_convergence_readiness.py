"""Run only with tests.support.isolated and its queue-specific worker."""

import os

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine

from apps.api.app import create_app
from packages.core.config.settings import Settings
from tests.support.worker_guard import require_worker, validate


# This requires a live worker. CI stops it between integration and unit tests.
@pytest.mark.integration
@pytest.mark.asyncio
async def test_isolated_consumer_and_dependencies_are_visible():
    if not os.getenv("AGENTHUB_TEST_ISOLATION_ID"):
        pytest.skip("Requires the isolated test launcher")
    validate(os.environ)
    from apps.worker.celery_app import celery_app

    settings = Settings(_env_file=None, ready_timeout_ms=3000, dependencies_token="local-probe")
    require_worker(celery_app, settings)
    app = create_app(settings)
    engine = create_async_engine(settings.database_url)
    app.state.db_engine = engine
    try:
        async with (
            Redis.from_url(settings.redis_url) as broker,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/"
            ) as client,
        ):
            app.state.redis = broker
            assert (await client.get("ready")).status_code == 200
            assert (await client.get("dependencies")).status_code == 401
            response = await client.get(
                "dependencies", headers={"Authorization": "Bearer local-probe"}
            )
            assert response.status_code == 200
            states = response.json()["dependencies"]
            for name in ("postgres", "redis", "qdrant", "worker", "queue"):
                assert states[name] == "healthy", name
            assert states["backlog"] in {"pending", "empty"}
            assert states["broker_delivery"] in {"in_flight", "clear"}
            assert settings.test_queue not in response.text
    finally:
        await engine.dispose()
