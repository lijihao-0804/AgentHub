from __future__ import annotations

import asyncio
import ssl
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

import httpcore
import httpx
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from packages.model_gateway.adapters.litellm import provider_http as ph
from packages.model_gateway.egress import (
    ProviderEgressError,
    ProviderEgressPolicy,
    parse_provider_endpoint,
)
from tests.unit.test_provider_http_egress import _completion_body, _http_response

pytestmark = pytest.mark.asyncio
_LOCAL = ("127.0.0.1/32",)


def _tls(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False
        )
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    path = tmp_path / "local.pem"
    path.write_bytes(
        cert.public_bytes(pem)
        + key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(path)
    create = httpx.create_ssl_context

    def trusted(**kwargs):
        assert kwargs == {"verify": True, "trust_env": False}
        context = create(**kwargs)
        context.load_verify_locations(cadata=cert.public_bytes(pem).decode())
        return context

    monkeypatch.setattr(httpx, "create_ssl_context", trusted)
    return server


@pytest_asyncio.fixture
async def local_tls(tmp_path, monkeypatch):
    connections = []
    closed = []
    response = _http_response(
        _completion_body("gpt-synthetic"), extra_headers=(("Set-Cookie", "private=one"),)
    ).replace(b"Connection: close", b"Connection: keep-alive")

    async def serve(reader, writer):
        requests = []
        connections.append(requests)
        try:
            while True:
                headers = (await reader.readuntil(b"\r\n\r\n")).lower()
                size = headers.split(b"content-length: ")[1].split(b"\r\n")[0]
                await reader.readexactly(int(size))
                requests.append(headers)
                writer.write(response)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            closed.append(requests)

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=_tls(tmp_path, monkeypatch))
    async with server:
        try:
            yield f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1", connections
        finally:
            await ph.close_provider_http_pools()
            async with asyncio.timeout(3):
                while len(closed) != len(connections):
                    await asyncio.sleep(0.01)


async def _complete(url, secret="one", provider="openai", policy=None):
    async with ph.guarded_sdk_client(
        provider, url, secret, 3, policy=policy or ProviderEgressPolicy(_LOCAL)
    ) as bound:
        result = await bound.client.chat.completions.create(
            model="gpt-synthetic", messages=[{"role": "user", "content": "test"}]
        )
        assert result.choices[0].message.content == "guarded"


async def test_sdk_attempt_cannot_send_twice(local_tls):
    url, connections = local_tls
    async with ph.guarded_sdk_client(
        "openai", url, "one", 3, policy=ProviderEgressPolicy(_LOCAL)
    ) as bound:
        async with httpx.AsyncClient(transport=bound.transport) as client:
            await client.post(url)
            with pytest.raises(ph.ProviderEgressError):
                await client.post(url)
    assert sum(map(len, connections)) == 1


async def test_real_tls_reuse_across_sdk_clients_and_scope_isolation(local_tls, monkeypatch):
    url, connections = local_tls
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    await _complete(url)
    await _complete(url + "/", "two")
    assert len(connections) == 1
    first, second = connections[0]
    assert b"authorization: bearer one" in first
    assert b"authorization: bearer two" in second
    assert b"cookie:" not in second
    await _complete(url, provider="openai-compatible")
    await _complete(url + "/other")
    await _complete(url, policy=ProviderEgressPolicy(("127.0.0.0/8",)))
    assert len(connections) == 4
    await ph.close_provider_http_pools()
    await ph.close_provider_http_pools()
    await _complete(url)
    assert len(connections) == 5


async def test_warm_request_revalidates_dns_and_rotates_on_changed_answers(local_tls):
    url, connections = local_tls
    answers = iter([["127.0.0.1"], ["127.0.0.1", "10.0.0.1"], ["127.0.0.1", "127.0.0.2"]])

    async def resolve(host, port):
        return next(answers)

    policy = ProviderEgressPolicy(("127.0.0.0/8",), resolver=resolve)
    endpoint = parse_provider_endpoint(url)
    for index in range(3):
        transport = ph.GuardedProviderTransport(endpoint, policy, provider="openai")
        async with httpx.AsyncClient(transport=transport) as client:
            if index == 1:
                with pytest.raises(ProviderEgressError):
                    await client.post(url)
                assert transport.blocked_failure_code == ph.TARGET_FORBIDDEN
            else:
                await client.post(url)
                assert transport.blocked_failure_code is None
    assert [len(c) for c in connections] == [1, 1]


async def test_expiry_capacity_and_shutdown_drain(local_tls, monkeypatch):
    url, connections = local_tls
    monkeypatch.setattr(ph, "_MAX_PER_SCOPE", 1)
    monkeypatch.setattr(ph, "_TTL_SECONDS", 0.05)
    transport = ph.GuardedProviderTransport(
        parse_provider_endpoint(url), ProviderEgressPolicy(_LOCAL), provider="openai"
    )
    async with httpx.AsyncClient(transport=transport) as client:
        async with client.stream("POST", url) as response:
            with pytest.raises(httpcore.PoolTimeout):
                await client.post(url, timeout=httpx.Timeout(3, pool=0.03))
            assert len(connections) == 1
            await ph.close_provider_http_pools()
            assert await response.aread()
        await client.post(url)
        async with asyncio.timeout(2):
            while ph._registry().slots:
                await asyncio.sleep(0.01)
        await client.post(url)
        assert len(connections) == 3


async def test_loop_limit_waiter_revalidates_after_capacity_is_released(local_tls, monkeypatch):
    url, connections = local_tls
    monkeypatch.setattr(ph, "_MAX_CONNECTIONS", 1)
    calls = []

    async def resolve(host, port):
        calls.append(host)
        return ["127.0.0.1"]

    first = ph.GuardedProviderTransport(
        parse_provider_endpoint(url), ProviderEgressPolicy(_LOCAL), provider="openai"
    )
    second = ph.GuardedProviderTransport(
        parse_provider_endpoint(url),
        ProviderEgressPolicy(_LOCAL, resolver=resolve),
        provider="openai-compatible",
    )
    async with httpx.AsyncClient(transport=first) as a, httpx.AsyncClient(transport=second) as b:
        async with a.stream("POST", url) as response:
            with pytest.raises(httpcore.PoolTimeout):
                await b.post(url, timeout=httpx.Timeout(3, pool=0.03))
            assert calls == []
            assert await response.aread()
        await b.post(url)
        await a.post(url)
    assert calls == ["127.0.0.1"]
    assert [len(c) for c in connections] == [1, 1, 1]


async def test_reject_route_host_and_sni_overrides_before_dns():
    endpoint = parse_provider_endpoint("https://provider.example/v1")
    transport = ph.GuardedProviderTransport(endpoint, ProviderEgressPolicy())
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ProviderEgressError):
            await client.post(endpoint.url + "0")
        with pytest.raises(ProviderEgressError):
            await client.post(endpoint.url, headers={"Host": "other.example"})
        with pytest.raises(ProviderEgressError):
            await client.post(endpoint.url, extensions={"sni_hostname": "other.example"})


@pytest.mark.parametrize("provider", ["openai-compatible", "deepseek"])
async def test_litellm_reuses_connection_across_adapter_instances(local_tls, monkeypatch, provider):
    from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
    from packages.model_gateway.contracts import ModelMessage, ModelRequest
    from tests.unit.test_provider_http_egress import _profile

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER

    url, connections = local_tls
    profile, credential = _profile(provider, base_url=url, model="deepseek-chat")
    try:
        for _ in range(2):
            adapter = LiteLLMProviderAdapter(egress_policy=ProviderEgressPolicy(_LOCAL))
            response = await adapter.complete(
                profile,
                credential,
                ModelRequest(messages=(ModelMessage(role="user", content="synthetic"),)),
            )
            assert response.content == "guarded"
        assert [len(c) for c in connections] == [2]
    finally:
        await GLOBAL_LOGGING_WORKER.stop()
