"""Dedicated Coach startup and offline SDK cold/warm measurements."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from apps.api import app as api
from packages.core.config.settings import Settings


@pytest.mark.asyncio
@pytest.mark.parametrize("preconnect", [True, False])
@pytest.mark.parametrize("dedicated,testing", [(True, False), (False, False), (True, True)])
async def test_startup_scope_and_order(monkeypatch, dedicated, testing, preconnect):
    calls = []
    connections = Mock(close=AsyncMock())
    factory = Mock(return_value=connections)
    monkeypatch.setattr(api, "CoachConnections", factory)
    if preconnect:
        monkeypatch.setenv("AGENTHUB_COACH_PRECONNECT_DEEPSEEK", "1")
    else:
        monkeypatch.delenv("AGENTHUB_COACH_PRECONNECT_DEEPSEEK", raising=False)
    if dedicated:
        monkeypatch.setenv("AGENTHUB_COACH_TOKEN", "synthetic")
    else:
        monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)
    settings = Settings(_env_file=None, testing=True).model_copy(update={"testing": testing})
    monkeypatch.setattr(api, "configure_logging", lambda *_: None)
    monkeypatch.setattr(api, "warm_coach_sdk", lambda: calls.append("warm"))
    monkeypatch.setattr(api, "create_database", lambda *a, **kw: (AsyncMock(), None))
    monkeypatch.setattr(api.redis_asyncio, "from_url", lambda *a, **kw: AsyncMock())
    app = api.create_app(settings)
    enabled = dedicated and not testing and preconnect
    async with api.lifespan(app):
        calls.append("ready")
        assert app.state.coach_connections is (connections if enabled else None)
    assert app.state.coach_connections is None
    assert factory.call_count == connections.prepare.call_count == int(enabled)
    assert connections.close.await_count == int(enabled)
    assert calls == (["warm", "ready"] if dedicated and not testing else ["ready"])


@pytest.mark.asyncio
async def test_failed_import_restores_environment_and_blocks_ready(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", "synthetic")
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    monkeypatch.setattr(api, "configure_logging", lambda *_: None)
    monkeypatch.setitem(sys.modules, "litellm", None)
    settings = Settings(_env_file=None, testing=True).model_copy(update={"testing": False})
    app = api.create_app(settings)
    original = os.environ
    with pytest.raises(ModuleNotFoundError):
        async with api.lifespan(app):
            pytest.fail("startup succeeded without SDK")
    assert os.environ is original
    assert os.getenv("LITELLM_LOCAL_MODEL_COST_MAP") == "false"
    assert app.state.db_engine is app.state.redis is None


def test_fresh_process_offline_import_and_reentry():
    # Use a fresh interpreter even when a previous suite already imported LiteLLM.
    script = """
import os, sys, time
sys.path.insert(0, os.getcwd())
blocked = []
def audit(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto') or (
        event == 'open' and str(args[0]).endswith('.env')
    ):
        blocked.append(event)
        raise RuntimeError('unexpected I/O')
sys.addaudithook(audit)
from apps.api.app import warm_coach_sdk
from packages.model_gateway.adapters.litellm.adapter import _default_client
assert 'litellm' not in sys.modules
original = os.environ
start = time.perf_counter()
warm_coach_sdk()
cold = time.perf_counter() - start
assert os.environ is original and os.getenv('LITELLM_LOCAL_MODEL_COST_MAP') == 'false'
assert 'openai' in sys.modules and 'litellm.llms.custom_httpx.http_handler' in sys.modules
start = time.perf_counter()
sdk = _default_client()
from openai import AsyncOpenAI
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
warm = time.perf_counter() - start
assert not sys.modules['openai'].azure_ad_token and not sdk.api_key
from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info
assert sdk.model_cost and get_model_cost_map_source_info()['is_env_forced']
start = time.perf_counter()
warm_coach_sdk()
repeat = time.perf_counter() - start
assert sdk is _default_client() and not blocked
print(f'cold_ms={cold*1000:.3f} repeat_ms={repeat*1000:.3f} sdk_ms={warm*1000:.3f}')
"""
    env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ}
    env.update(
        AGENTHUB_MODEL_ADAPTER="litellm",
        LITELLM_MODE="DEV",
        LITELLM_LOCAL_MODEL_COST_MAP="false",
        AZURE_OPENAI_AD_TOKEN="synthetic",
        OPENAI_API_KEY="synthetic",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    print(result.stdout.strip().splitlines()[-1])
