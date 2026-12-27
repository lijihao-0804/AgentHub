import asyncio

import httpx
import pytest

from packages.core.config.settings import Settings
from packages.core.http.admission import InProcessAdmissionController
from packages.core.redaction import redact_value


@pytest.mark.asyncio
async def test_detach_and_cancel_after_a_wakeup_release_exactly_one_slot():
    control = InProcessAdmissionController(max_inflight=1)
    async with control.admit() as stream:
        stream.detach()
    assert control.snapshot().inflight == 1
    pending = asyncio.create_task(control.acquire())
    await asyncio.sleep(0)
    assert control.snapshot().waiting == 1
    stream.release()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    stream.release()
    async with asyncio.timeout(1), control.admit():
        assert control.snapshot().inflight == 1
    assert control.snapshot().inflight == control.snapshot().waiting == 0


def test_env_duplicates_rejected_without_values(tmp_path):
    from scripts.local_setup import check_env

    path = tmp_path / ".env"
    path.write_text("AGENTHUB_AUTH_JWT_SECRET=canary\nexport agenthub_auth_jwt_secret=second\n")
    with pytest.raises(ValueError, match="Duplicate") as caught:
        check_env(path)
    assert "canary" not in str(caught.value)


@pytest.mark.parametrize(
    "sample",
    [
        "Authorization: Basic syntheticVALUE",
        "Cookie: a=VALUE; b=other",
        "postgresql+asyncpg://user:VALUE@db/app",
        "AKIA00000VALUE000000",
        "github_pat_1234567890VALUE",
        "AIza0000000000VALUE",
        "xoxb-aaaaaaaaaaVALUE",
        "-----BEGIN RSA PRIVATE KEY-----\nVALUE\n-----END RSA PRIVATE KEY-----",
    ],
)
def test_redact_transport_and_provider_secrets(sample):
    assert "VALUE" not in redact_value(sample)


def test_configuration_rendering_does_not_publish_secrets():
    settings = Settings(
        _env_file=None,
        credential_master_key="private-value",
        knowledge_onyx_selector_api_key="private-value",
        redis_url="redis://:private-value@localhost",
        auth_jwt_secret="private-value" * 4,
    )
    assert "private-value" not in repr(settings)
    assert "private-value" not in settings.model_dump_json()


@pytest.mark.asyncio
async def test_dependency_details_require_scoped_probe_and_errors_keep_headers(monkeypatch):
    from apps.api import app as api

    monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)
    settings = Settings(_env_file=None, testing=True, dependencies_token="probe")
    app = api.create_app(settings)
    hits = []

    async def probe(*_):
        hits.append(True)
        return {"postgres": "healthy"}

    monkeypatch.setattr(api, "probe_dependencies", probe)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        denied = await c.get("/api/v1/dependencies")
        assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
        assert denied.headers["x-frame-options"] == "DENY" and not hits
        assert "nosniff" in denied.headers["x-content-type-options"]
        assert (
            await c.get("/api/v1/dependencies", headers={"Authorization": "Bearer probe"})
        ).status_code == 200
        assert len(hits) == 1
        wrong = await c.post("/api/v1/health")
        assert wrong.status_code == 405 and "GET" in wrong.headers["allow"]


def test_windows_entrypoint_creates_a_selector_without_reload(monkeypatch):
    import uvicorn

    from scripts import serve_api

    found = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: found.update(kw))
    monkeypatch.setattr(serve_api.sys, "platform", "win32")
    serve_api.main([])
    assert not found["reload"] and found["loop"] == "asyncio:SelectorEventLoop"
    factory = uvicorn.Config("unused", loop=found["loop"]).get_loop_factory()
    loop = factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()


def test_each_beat_message_is_bounded():
    from apps.worker.celery_app import create_celery_app

    app = create_celery_app(Settings(_env_file=None, testing=True))
    assert "recover-summary-leases" in app.conf.beat_schedule
    for row in app.conf.beat_schedule.values():
        assert 0 < row["options"]["expires"] <= row["schedule"]
