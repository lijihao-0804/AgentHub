"""Authentication for the three bundled, synthetic business MCP servers.

The local launcher starts separate processes with no shared credentials for
these fixtures. Only its fixed loopback endpoints use per-start signing keys.
Other deployments require explicit context grants or a server-specific secret.
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import tempfile
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from uuid import UUID

from starlette.responses import PlainTextResponse

from packages.mcp.auth import ContextVerifier, legacy_headers

_DEMOS = {
    "http://127.0.0.1:8941/mcp": "ops-mcp",
    "http://127.0.0.1:8942/mcp": "warehouse-mcp",
    "http://127.0.0.1:8943/mcp": "commerce-mcp",
}
_RUNTIME = Path(__file__).resolve().parents[2] / ".scratch" / "local-mcp"
_workspace: ContextVar[str | None] = ContextVar("local_mcp_workspace", default=None)


def local_workspace() -> str:
    # Direct in-process fixture handlers are independent of all HTTP identities.
    return _workspace.get() or "in-process"


def _portfolio() -> bool:
    # scripts.portfolio_runtime uses a separate Ops server on its own port.
    return (
        os.environ.get("AGENTHUB_ENVIRONMENT") == "test"
        and os.environ.get("AGENTHUB_API_PROXY_TARGET") == "http://127.0.0.1:8040"
    )


def _publish_local_key(audience: str) -> str:
    _RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _RUNTIME.resolve() != _RUNTIME.absolute():
        raise RuntimeError("Invalid local MCP runtime directory")
    key = secrets.token_hex(32)
    with tempfile.NamedTemporaryFile(dir=_RUNTIME, delete=False) as handle:
        handle.write(key.encode("ascii"))
    os.replace(handle.name, _RUNTIME / audience)
    return key


def local_demo_headers(endpoint: str, workspace: UUID) -> dict[str, str]:
    portfolio = _portfolio() and endpoint == "http://127.0.0.1:8946/mcp"
    audience = "ops-mcp" if portfolio else _DEMOS.get(endpoint)
    if not audience:
        return {}
    role = audience.replace("-", "_").upper()
    key = os.environ.get(f"{role}_CONTEXT_SECRET", "").strip()
    if not key:
        try:
            path = _RUNTIME / ("portfolio-ops" if portfolio else audience)
            if path.resolve() != path.absolute() or path.stat().st_size != 64:
                return {}
            key = path.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            return {}
        if not re.fullmatch("[a-f0-9]{64}", key):
            return {}
    # A disabled context policy must not disclose the actual workspace ID.
    partition = hmac.digest(key.encode(), workspace.bytes, "sha256").hex()
    return legacy_headers(partition, key, audience=audience)


class LocalMcpAccess:
    def __init__(
        self, app: Any, audience: str, host: str, port: int, path: str, secret: str | None
    ) -> None:
        self.app = app
        self.verifier = ContextVerifier(audience)
        role = audience.replace("-", "_")
        self._secret = (secret or os.environ.get(f"{role.upper()}_CONTEXT_SECRET", "")).strip()
        portfolio = _portfolio() and audience == "ops-mcp"
        self._local = (
            not self._secret
            and (os.environ.get("AGENTHUB_PROCESS_ROLE") == role or portfolio)
            and _DEMOS.get(f"http://{host}:{port}{path}") == audience
        )
        if self._local:
            self._secret = _publish_local_key("portfolio-ops" if portfolio else audience)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        local = client and client[0] == "127.0.0.1"
        claims = self.verifier.verify(
            scope.get("headers", ()), legacy_secret=self._secret if local or not self._local else ""
        )
        if not claims:
            await PlainTextResponse("Authentication required", status_code=401)(
                scope, receive, send
            )
            return
        token = _workspace.set("verified:" + claims["workspace_id"])
        try:
            await self.app(scope, receive, send)
        finally:
            _workspace.reset(token)
