"""P0 regression tests: workspace isolation, SSRF hop-by-hop PDF download, and MCP governance."""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any

import httpcore2
import httpx2
import pytest

from apps.literature_mcp.server import (
    INGEST_PAPER_TO_RAG,
    LIST_LIBRARY_PAPERS,
    QUERY_LIBRARY_RAG,
    SAVE_PAPER_TO_LIBRARY,
    _ingest_to_rag,
    _list_library,
    _query_library_rag,
    _save_to_library,
    bind_trusted_workspace,
)
from apps.literature_mcp.sources import (
    ExternalScholarlySources,
    InstitutionalAccessConfig,
    OutboundPolicyError,
    build_institutional_access_hint,
    build_safe_pdf_filename,
    validate_outbound_url,
)
from packages.knowledge.literature_library import LiteratureLibraryStore


class _FakeOpenAlex:
    def __init__(self, records: dict[str, dict[str, Any]]) -> None:
        self._records = records

    async def get_work(self, work_id: str) -> dict[str, Any]:
        rec = self._records[f"openalex:{work_id}"]
        return {
            "id": f"https://openalex.org/{work_id}",
            "display_name": rec["title"],
            "publication_year": rec["year"],
            "doi": f"https://doi.org/{rec['doi']}",
            "cited_by_count": rec["citation_count"],
            "authorships": [{"author": {"display_name": a}} for a in rec["authors"]],
            "primary_location": {"source": {"display_name": rec["venue"]}},
            "abstract_inverted_index": {
                word: [idx] for idx, word in enumerate(rec["abstract"].split())
            },
        }


# ---------------------------------------------------------------------------
# P0-1.1: Workspace Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_literature_library_isolates_workspaces_and_fails_closed(tmp_path: Path) -> None:
    store = LiteratureLibraryStore(db_path=tmp_path / "lit.sqlite3")
    client = _FakeOpenAlex(
        {
            "openalex:W1": {
                "paper_id": "openalex:W1",
                "title": "Alpha Battery Paper",
                "authors": ["A. Researcher"],
                "year": 2025,
                "venue": "Nature Energy",
                "doi": "10.1038/alpha",
                "abstract": "Solid state electrolytes for alpha workspace.",
                "url": "https://doi.org/10.1038/alpha",
                "citation_count": 10,
            },
            "openalex:W2": {
                "paper_id": "openalex:W2",
                "title": "Beta Catalyst Paper",
                "authors": ["B. Researcher"],
                "year": 2025,
                "venue": "JACS",
                "doi": "10.1021/beta",
                "abstract": "Electrocatalysts for beta workspace.",
                "url": "https://doi.org/10.1021/beta",
                "citation_count": 20,
            },
        }
    )
    inst = InstitutionalAccessConfig()

    # Pre-seed an unassigned historical "default" row directly in store
    store.save_paper(
        workspace_id="default",
        paper=client._records["openalex:W1"],
        collection="legacy",
    )

    # 1. Missing trusted workspace context must fail closed
    with pytest.raises(Exception, match="Trusted workspace context"):
        await _save_to_library(
            client, client, inst, store, {"paper_id": "openalex:W1", "fetch_sections": False}
        )
    with pytest.raises(Exception, match="Trusted workspace context"):
        _list_library(store, {})
    with pytest.raises(Exception, match="Trusted workspace context"):
        _ingest_to_rag(store, {"paper_id": "openalex:W1"})
    with pytest.raises(Exception, match="Trusted workspace context"):
        _query_library_rag(store, {"query": "electrolytes"})

    # 2. Save, index, and query inside ws-alpha
    with bind_trusted_workspace("ws-alpha"):
        await _save_to_library(
            client, client, inst, store, {"paper_id": "openalex:W1", "fetch_sections": False}
        )
        _ingest_to_rag(store, {"paper_id": "openalex:W1"})
        listed_a = _list_library(store, {})
        assert [p["paper_id"] for p in listed_a["papers"]] == ["openalex:W1"]
        rag_a = _query_library_rag(store, {"query": "electrolytes"})
        assert rag_a["workspace_id"] == "ws-alpha"
        assert rag_a["total_hits"] >= 1

        # 3. Mismatched workspace_id argument must be rejected
        with pytest.raises(Exception, match="does not match"):
            _list_library(store, {"workspace_id": "ws-beta"})

    # 4. ws-beta cannot see ws-alpha or legacy "default"
    with bind_trusted_workspace("ws-beta"):
        assert _list_library(store, {})["papers"] == []
        assert _query_library_rag(store, {"query": "electrolytes"})["total_hits"] == 0
        await _save_to_library(
            client, client, inst, store, {"paper_id": "openalex:W2", "fetch_sections": False}
        )
        _ingest_to_rag(store, {"paper_id": "openalex:W2"})
        listed_b = _list_library(store, {})
        assert [p["paper_id"] for p in listed_b["papers"]] == ["openalex:W2"]

    # 5. Model-facing input schemas must not expose workspace_id
    from apps.literature_mcp.server import TOOLS

    tool_map = {t.name: t for t in TOOLS}
    for name in (
        SAVE_PAPER_TO_LIBRARY,
        LIST_LIBRARY_PAPERS,
        INGEST_PAPER_TO_RAG,
        QUERY_LIBRARY_RAG,
    ):
        assert "workspace_id" not in tool_map[name].input_schema["properties"]


# ---------------------------------------------------------------------------
# P0-1.2 & P2: SSRF Hop-by-Hop Validation, Streaming Cap, Filenames, EZproxy
# ---------------------------------------------------------------------------


def test_validate_outbound_url_blocks_private_and_loopback() -> None:
    with pytest.raises(OutboundPolicyError) as exc1:
        validate_outbound_url("http://127.0.0.1/secret.pdf")
    assert exc1.value.code == "OUTBOUND_IP_BLOCKED"

    with pytest.raises(OutboundPolicyError) as exc2:
        validate_outbound_url("http://169.254.169.254/latest/meta-data/")
    assert exc2.value.code == "OUTBOUND_IP_BLOCKED"

    with pytest.raises(OutboundPolicyError) as exc3:
        validate_outbound_url("file:///etc/passwd")
    assert exc3.value.code == "OUTBOUND_SCHEME_BLOCKED"

    with pytest.raises(OutboundPolicyError) as exc4:
        validate_outbound_url(
            "https://rebind.example.org/paper.pdf",
            dns_resolver=lambda _h, _p: ("93.184.216.34", "10.0.0.5"),
        )
    assert exc4.value.code == "OUTBOUND_IP_BLOCKED"


@pytest.mark.asyncio
async def test_pdf_download_validates_every_redirect_hop_and_blocks_ssrf(tmp_path: Path) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "openreview.net":
            return httpx2.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        return httpx2.Response(200, content=b"%PDF-1.7\nshould never reach")

    sources = ExternalScholarlySources(
        transport=httpx2.MockTransport(handler),
        dns_resolver=lambda host, _port: (
            ("93.184.216.34",) if host == "openreview.net" else ("169.254.169.254",)
        ),
    )
    result = await sources.download_paper_pdf(
        paper_id="openreview:abc123", download_dir=tmp_path
    )
    assert result["status"] == "POLICY_BLOCKED"
    assert all("169.254.169.254" not in u for u in seen_urls)
    assert any(d.get("code") == "OUTBOUND_IP_BLOCKED" for d in result["diagnostics"])


@pytest.mark.asyncio
async def test_pdf_download_allows_valid_redirect_and_separates_same_title_files(
    tmp_path: Path,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "openreview.net":
            return httpx2.Response(
                302, headers={"Location": "https://cdn.example.org/final.pdf"}
            )
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/pdf"},
            content=b"%PDF-1.7\nvalid paper bytes",
        )

    sources = ExternalScholarlySources(
        transport=httpx2.MockTransport(handler),
        dns_resolver=lambda _host, _port: ("93.184.216.34",),
    )
    res1 = await sources.download_paper_pdf(
        paper_id="openreview:paperA", title="Same Title", download_dir=tmp_path
    )
    res2 = await sources.download_paper_pdf(
        paper_id="openreview:paperB", title="Same Title", download_dir=tmp_path
    )
    assert res1["status"] == "DOWNLOADED"
    assert res2["status"] == "DOWNLOADED"
    assert res1["saved_path"] != res2["saved_path"]
    assert Path(res1["saved_path"]).exists()
    assert Path(res2["saved_path"]).exists()


@pytest.mark.asyncio
async def test_pdf_download_enforces_redirect_limit(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        hop = int(request.url.params.get("hop", "0"))
        return httpx2.Response(
            302, headers={"Location": f"https://openreview.net/pdf?id=loop&hop={hop + 1}"}
        )

    sources = ExternalScholarlySources(
        transport=httpx2.MockTransport(handler),
        dns_resolver=lambda _host, _port: ("93.184.216.34",),
    )
    res = await sources.download_paper_pdf(paper_id="openreview:loop", download_dir=tmp_path)
    assert res["status"] == "POLICY_BLOCKED"
    assert any(d.get("code") == "OUTBOUND_TOO_MANY_REDIRECTS" for d in res["diagnostics"])


def test_ezproxy_url_encodes_reserved_query_and_fragment_chars() -> None:
    cfg = InstitutionalAccessConfig(
        institution_name="NJU",
        ezproxy_prefix="https://proxy.nju.edu.cn/login?url=",
    )
    hint = build_institutional_access_hint(
        doi=None,
        url="https://example.org/paper?a=1&b=2#sec3",
        config=cfg,
    )
    proxied = hint["proxied_url"]
    assert proxied is not None
    assert "a=1&b=2#sec3" not in proxied
    assert "%3Fa%3D1%26b%3D2%23sec3" in proxied


def test_build_safe_pdf_filename_avoids_same_title_year_collision() -> None:
    f1 = build_safe_pdf_filename(title="Attention", doi="10.1000/aaa", year=2025)
    f2 = build_safe_pdf_filename(title="Attention", doi="10.1000/bbb", year=2025)
    assert f1 != f2
    assert f1.startswith("2025_Attention_")
    assert f1.endswith(".pdf")


@pytest.mark.asyncio
async def test_trusted_workspace_middleware_rejects_unsigned_and_forged_headers() -> None:
    from apps.literature_mcp.server import (
        _TRUSTED_WORKSPACE_ID,
        _TrustedWorkspaceMiddleware,
        sign_workspace_context,
    )

    observed: list[str | None] = []

    async def inner_app(_scope, _receive, _send) -> None:
        observed.append(_TRUSTED_WORKSPACE_ID.get())

    mw = _TrustedWorkspaceMiddleware(inner_app, context_secret="shared-secret")

    # Missing signature -> rejected (None)
    await mw(
        {"type": "http", "headers": [(b"x-agenthub-workspace-id", b"ws-alpha")]},
        None,
        None,
    )
    # Forged signature -> rejected (None)
    await mw(
        {
            "type": "http",
            "headers": [
                (b"x-agenthub-workspace-id", b"ws-alpha"),
                (b"x-agenthub-context-signature", b"deadbeef"),
            ],
        },
        None,
        None,
    )
    # Wrong audience signature -> rejected (None)
    wrong_aud_sig = sign_workspace_context(
        "ws-alpha", "shared-secret", audience="commerce-mcp"
    ).encode("ascii")
    await mw(
        {
            "type": "http",
            "headers": [
                (b"x-agenthub-workspace-id", b"ws-alpha"),
                (b"x-agenthub-context-signature", wrong_aud_sig),
            ],
        },
        None,
        None,
    )
    # Valid HMAC signature -> accepted ("ws-alpha")
    sig = sign_workspace_context("ws-alpha", "shared-secret").encode("ascii")
    await mw(
        {
            "type": "http",
            "headers": [
                (b"x-agenthub-workspace-id", b"ws-alpha"),
                (b"x-agenthub-context-signature", sig),
            ],
        },
        None,
        None,
    )
    assert observed == [None, None, None, "ws-alpha"]


@pytest.mark.asyncio
async def test_pinned_outbound_transport_connects_to_validated_ip_with_sni() -> None:
    from apps.literature_mcp.sources import _PinnedOutboundTransport

    captured: list[httpx2.Request] = []

    class _InnerCapture(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            captured.append(request)
            return httpx2.Response(200, content=b"%PDF-1.7\nok")

    transport = _PinnedOutboundTransport(
        pinned_ip="93.184.216.34",
        original_host="www.nature.com",
        inner=_InnerCapture(),
    )
    async with httpx2.AsyncClient(transport=transport) as client:
        resp = await client.get("https://www.nature.com/articles/test.pdf")
    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0].url.host == "93.184.216.34"
    assert captured[0].headers["host"] == "www.nature.com"
    assert captured[0].extensions.get("sni_hostname") == "www.nature.com"
    assert isinstance(captured[0].extensions.get("sni_hostname"), str)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "pinned_ip", "proxy_scheme", "request_line", "tls_hosts"),
    [
        (
            "https://publisher.example:8443/paper",
            "93.184.216.34",
            "http",
            b"CONNECT 93.184.216.34:8443 HTTP/1.1",
            ["publisher.example"],
        ),
        (
            "https://publisher.example:8443/paper",
            "2606:4700::1111",
            "https",
            b"CONNECT [2606:4700::1111]:8443 HTTP/1.1",
            ["proxy.example", "publisher.example"],
        ),
        (
            "http://publisher.example:8080/paper",
            "2606:4700::1111",
            "http",
            b"GET http://[2606:4700::1111]:8080/paper HTTP/1.1",
            [],
        ),
    ],
)
async def test_scholarly_proxy_sends_numeric_authority_and_preserves_tls_identity(
    monkeypatch, url, pinned_ip, proxy_scheme, request_line, tls_hosts
) -> None:
    writes: list[bytes] = []
    handshakes: list[str | None] = []
    replies = [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"]
    if tls_hosts and url.startswith("https:"):
        replies.insert(0, b"HTTP/1.1 200 Connection Established\r\n\r\n")

    class ProxyStream(httpcore2.AsyncNetworkStream):
        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return replies.pop(0)

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            if buffer:
                writes.append(buffer)

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
            assert ssl_context.check_hostname
            handshakes.append(server_hostname)
            return self

        async def aclose(self) -> None:
            pass

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        assert (host, port) == ("proxy.example", 8081)
        return ProxyStream()

    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", connect_tcp)
    monkeypatch.setenv(f"{httpx2.URL(url).scheme}_proxy", f"{proxy_scheme}://proxy.example:8081")
    monkeypatch.setenv("no_proxy", "unrelated.example")
    sources = ExternalScholarlySources(dns_resolver=lambda _host, _port: (pinned_ip,))
    status, _, body, _ = await sources._safe_stream_get(url)

    assert (status, body) == (200, b"ok")
    assert writes[0].split(b"\r\n", 1)[0] == request_line
    assert b"host: " + httpx2.URL(url).netloc in writes[-1].lower()
    assert handshakes == tls_hosts


@pytest.mark.parametrize("no_proxy", ["publisher.example", "publisher.example:8443", "*"])
def test_scholarly_environment_proxy_honors_no_proxy(monkeypatch, no_proxy) -> None:
    from apps.literature_mcp.sources import _environment_proxy

    monkeypatch.setenv("https_proxy", "proxy.example:8081")
    monkeypatch.setenv("no_proxy", no_proxy)
    assert _environment_proxy(httpx2.URL("https://publisher.example:8443/paper")) is None
    if no_proxy != "*":
        proxy = _environment_proxy(httpx2.URL("https://unrelated.example/paper"))
        assert proxy is not None
        assert proxy.url.host == "proxy.example"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other_origin",
    [
        "https://cdn.example/paper",
        "https://publisher.example:8443/paper",
        "http://publisher.example/paper",
    ],
)
async def test_redirect_preserves_headers_only_until_first_origin_change(other_origin) -> None:
    requests: list[httpx2.Request] = []
    destinations = ["/same-origin", other_origin, "https://publisher.example/final"]

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if destinations:
            return httpx2.Response(302, headers={"Location": destinations.pop(0)})
        return httpx2.Response(200)

    sources = ExternalScholarlySources(
        transport=httpx2.MockTransport(handler),
        dns_resolver=lambda _host, _port: ("93.184.216.34",),
    )
    credentials = {"X-ELS-APIKey": "key", "x-els-insttoken": "token", "Authorization": "Bearer t"}
    status, _, _, _ = await sources._safe_stream_get(
        "https://publisher.example/start",
        extra_headers=credentials,
    )

    assert status == 200
    assert len(requests) == 4
    for key, value in credentials.items():
        assert [request.headers.get(key) for request in requests] == [value, value, None, None]
    assert all(
        request.headers["User-Agent"] == "agenthub-literature-mcp/0.2.0" for request in requests
    )


@pytest.mark.asyncio
async def test_ieee_arnumber_resolution_blocks_ssrf_redirect() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        if request.url.host == "doi.org":
            return httpx2.Response(
                302, headers={"Location": "http://127.0.0.1/document/9999999/"}
            )
        return httpx2.Response(200)

    sources = ExternalScholarlySources(
        transport=httpx2.MockTransport(handler),
        dns_resolver=lambda host, _port: (
            ("93.184.216.34",) if host == "doi.org" else ("127.0.0.1",)
        ),
    )
    arnumber = await sources.resolve_ieee_arnumber("10.1109/CVPR.2024.00001")
    assert arnumber is None
    assert all("127.0.0.1" not in u for u in seen)
