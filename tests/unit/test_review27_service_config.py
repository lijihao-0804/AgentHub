"""Production bootstrap and UTC rollover at the admission boundary."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from cryptography.fernet import Fernet

from packages.core.config.settings import Settings
from packages.core.http.quota import QuotaError, RedisWorkspaceAdmission, RunLimits

ROOT = Path(__file__).resolve().parents[2]


def test_service_keys_checked_before_traffic():
    key, old = (Fernet.generate_key().decode() for _ in range(2))
    s = Settings(
        _env_file=None,
        environment="production",
        testing=False,
        auth_jwt_secret="synthetic" * 6,
        credential_master_key=key,
        credential_previous_master_keys=[old],
    )
    s.validate_service_keys()
    assert old not in repr(s) and "credential_previous_master_keys" not in s.model_dump()
    for invalid in ("", "short", old, key.rstrip("=")):
        with pytest.raises(RuntimeError, match="AGENTHUB_CREDENTIAL_MASTER_KEY"):
            s.model_copy(update={"credential_master_key": invalid}).validate_service_keys()


@pytest.mark.asyncio
async def test_credentialed_cors_preflight_requires_explicit_origin(monkeypatch):
    from apps.api.app import create_app

    monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)
    good = "https://desk.example.org"
    for bad in (
        "*",
        "http://remote.example.org",
        good + "/path",
        "https://*.example.org",
        "https://x@y",
        good + ":",
    ):
        with pytest.raises(ValueError):
            Settings(_env_file=None, auth_allowed_origins=[bad])
    app = create_app(Settings(_env_file=None, testing=True, auth_allowed_origins=[good]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api.example.org"
    ) as c:
        for origin in (good, good + ".invalid"):
            response = await c.options(
                "/api/v1/auth/refresh",
                headers={"origin": origin, "access-control-request-method": "POST"},
            )
            assert response.headers.get("access-control-allow-origin") == (
                good if origin == good else None
            )


def test_trust_proxy_requires_explicit_network(monkeypatch):
    from scripts import serve_api

    run = Mock()
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.delenv("AGENTHUB_TRUSTED_PROXY_IPS", raising=False)
    serve_api.main([])
    assert not run.call_args.kwargs["proxy_headers"]
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", "127.0.0.1")
    serve_api.main([])
    assert run.call_args.kwargs["forwarded_allow_ips"] == "127.0.0.1"
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", "0.0.0.0/0")
    with pytest.raises(SystemExit):
        serve_api.main([])


@pytest.mark.asyncio
async def test_only_before_write_utc_rollover_allows_new_keys():
    from tests.unit.test_plat04_quota import configured

    for status in (-1, -2):
        _, ctx, _, redis, _ = configured()
        redis.eval.side_effect = [status, 0]
        redis.time.side_effect = [(2678399, 0), (2678400, 0)]
        admission = RedisWorkspaceAdmission(redis, RunLimits(1, 2))
        if status == -1:
            with pytest.raises(QuotaError):
                async with admission.admit(ctx):
                    pytest.fail("must not replay ambiguous admissions")
            assert redis.eval.await_count == 1
        else:
            async with admission.admit(ctx):
                assert redis.eval.await_count == 2
                calls = redis.eval.await_args_list
                assert calls[0].args[4].endswith(":197001")
                assert calls[1].args[4].endswith(":197002")


@pytest.mark.skipif(not shutil.which("docker"), reason="requires Docker Compose CLI only")
@pytest.mark.parametrize("configured", [False, True])
def test_container_settings_are_parseable_with_optional_services(tmp_path, configured):
    envfile = tmp_path / "config"
    envfile.write_text(
        "AGENTHUB_AUTH_JWT_SECRET="
        + "z" * 48
        + "\nAGENTHUB_CREDENTIAL_MASTER_KEY="
        + Fernet.generate_key().decode()
        + "\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTHUB_")}
    workspace = "00000000-0000-4000-8000-000000000001"
    values = {
        "AGENTHUB_VECTOR_GC": {workspace: {"apply": False}},
        "AGENTHUB_RUN_RETENTION_DAYS": {workspace: 30},
        "AGENTHUB_APPROVAL_WEBHOOKS": {workspace: {"secret": "synthetic"}},
    }
    if configured:
        env.update({key: json.dumps(value) for key, value in values.items()})
    config = json.loads(
        subprocess.check_output(
            [
                "docker",
                "compose",
                "--env-file",
                str(envfile),
                "-f",
                str(ROOT / "docker-compose.yml"),
                "--profile",
                "web",
                "config",
                "--format",
                "json",
            ],
            cwd=tmp_path,
            env=env,
        )
    )
    services = config["services"]
    assert "web" in services
    for name in ("worker", "api", "beat"):
        role = services[name]
        if name != "beat":
            assert role["depends_on"]["qdrant"]["condition"] == "service_healthy"
        from unittest.mock import patch

        with patch.dict(
            os.environ, {k: v for k, v in role["environment"].items() if v is not None}, clear=True
        ):
            settings = Settings(_env_file=None)
            if name != "beat":
                settings.validate_service_keys()
            if name == "api":
                assert settings.auth_allowed_origins == ("http://127.0.0.1:3000",)
            else:
                for key, expected in values.items():
                    if key == "AGENTHUB_APPROVAL_WEBHOOKS" and name == "beat":
                        continue
                    assert json.loads(os.environ[key]) == (expected if configured else {})
        assert "healthcheck" in role
