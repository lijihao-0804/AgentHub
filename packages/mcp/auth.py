"""Deployment grants bound to an exact MCP destination. Keys never enter connection rows."""

import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    TypeAdapter,
    model_validator,
)

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.mcp.models import McpAuthType

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
ContextField = Literal["workspace_id", "organization_id", "user_id", "research_profile"]
CONTEXT_HEADERS = {
    "workspace_id": "X-AgentHub-Workspace-Id",
    "organization_id": "X-AgentHub-Organization-Id",
    "user_id": "X-AgentHub-User-Id",
    "research_profile": "X-AgentHub-Research-Profile",
    "audience": "X-AgentHub-Context-Audience",
    "key_version": "X-AgentHub-Context-Key-Version",
    "connection_id": "X-AgentHub-Context-Connection-Id",
    "timestamp": "X-AgentHub-Context-Timestamp",
    "nonce": "X-AgentHub-Context-Nonce",
}
SIGNATURE = "X-AgentHub-Context-Signature"
ALLOWED_HEADERS = {name.lower() for name in (*CONTEXT_HEADERS.values(), SIGNATURE)}


class McpContextPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: StrictBool = False
    audience: Identifier | None = None
    key_version: Identifier | None = None
    fields: tuple[ContextField, ...] = ("workspace_id",)

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if self.enabled and not (self.audience and self.key_version):
            raise ValueError("Signing requires audience and key version")
        if "workspace_id" not in self.fields or len(set(self.fields)) != len(self.fields):
            raise ValueError("Unique fields including workspace_id required")
        return self


class _Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    workspace_id: UUID
    connection_id: UUID
    endpoint_url: str
    audience: Identifier
    key_version: Identifier
    fields: tuple[ContextField, ...] = ("workspace_id",)
    secret: SecretStr = Field(min_length=32)


_GRANTS = TypeAdapter(list[_Grant])


def signed_headers(
    policy: McpContextPolicy,
    workspace_id: UUID,
    connection_id: UUID,
    endpoint_url: str,
    context: WorkspaceExecutionContext | None,
) -> dict[str, str]:
    """Sign compact sorted JSON of transmitted claims using the field names above."""
    if not policy.enabled:
        return {}
    try:
        grants = _GRANTS.validate_json(os.environ.get("AGENTHUB_MCP_CONTEXT_GRANTS", "[]"))
    except ValueError:
        raise ValueError("Invalid context grants") from None
    matches = [
        g
        for g in grants
        if g.workspace_id == workspace_id
        and g.connection_id == connection_id
        and g.endpoint_url == endpoint_url
        and g.audience == policy.audience
        and g.key_version == policy.key_version
    ]
    if (
        len(matches) != 1
        or not set(policy.fields) <= set(matches[0].fields)
        or (context and UUID(str(context.workspace_id)) != workspace_id)
    ):
        raise ValueError("No unique context grant")
    claims = {
        "workspace_id": str(workspace_id),
        "connection_id": str(connection_id),
        "audience": str(policy.audience),
        "key_version": str(policy.key_version),
    }
    if context:
        for name in policy.fields:
            if name == "workspace_id":
                continue
            value = getattr(context.organization if name == "organization_id" else context, name)
            if value is not None:
                if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
                    raise ValueError("Invalid context field")
                claims[name] = value
    key = matches[0].secret.get_secret_value()
    if len(key.strip()) < 32:
        raise ValueError("Empty signing key")
    return SignedContext(claims, key)


def _mac(claims: Mapping[str, str], key: str) -> str:
    payload = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
    return hmac.digest(key.encode(), payload, "sha256").hex()


class SignedContext(dict[str, str]):
    """One lease's signing material. Each HTTP message needs its own nonce."""

    def __init__(self, claims: dict[str, str], key: str, *, legacy: bool = False):
        self._claims = dict(claims)
        self._key = SecretStr(key)
        self._legacy = legacy
        super().__init__(self.fresh())

    def fresh(self) -> dict[str, str]:
        claims = dict(self._claims, timestamp=str(int(time.time())), nonce=secrets.token_hex(16))
        signature = _mac(claims, self._key.get_secret_value())
        if self._legacy:
            # Preserve the two-header local contract. A bare timeless digest
            # is never accepted. Profile, audience and freshness are all signed.
            signature = f"v2.{claims.pop('timestamp')}.{claims.pop('nonce')}.{signature}"
            claims.pop("audience")
        return {**{CONTEXT_HEADERS[k]: v for k, v in claims.items()}, SIGNATURE: signature}

    def pool_identity(self) -> str:
        # Keep the pool stable across nonces, but retire it on a key/claim change.
        return _mac(
            {"format": "legacy" if self._legacy else "standard", **self._claims},
            self._key.get_secret_value(),
        )


def legacy_headers(
    workspace: str, key: str, *, audience: str = "literature-mcp", profile: str | None = None
) -> SignedContext:
    claims = {"workspace_id": workspace, "audience": audience}
    if profile:
        claims["research_profile"] = profile
    if not key.strip() or not all(_FIELD.fullmatch(v) for v in claims.values()):
        raise ValueError("Invalid signed context")
    return SignedContext(claims, key, legacy=True)


_FIELD = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_HEADER_FIELDS = {value.lower(): name for name, value in CONTEXT_HEADERS.items()}


class ContextVerifier:
    """Receiver for a single local MCP app. Nonce consumption is process-local."""

    def __init__(self, audience: str):
        self.audience = audience
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def verify(
        self, headers: Iterable[tuple[bytes, bytes]], *, legacy_secret: str = ""
    ) -> dict[str, str] | None:
        try:
            values: dict[str, str] = {}
            for raw_name, raw_value in headers:
                name = raw_name.decode("ascii").lower()
                if name not in ALLOWED_HEADERS:
                    continue
                if name in values:
                    return None
                values[name] = raw_value.decode("ascii")
            signature = values.pop(SIGNATURE.lower(), "")
            if not signature:
                return None
            claims = {_HEADER_FIELDS[k]: v for k, v in values.items()}
            if not claims.get("workspace_id") or not all(
                _FIELD.fullmatch(v) for v in claims.values()
            ):
                return None
            if signature.startswith("v2."):
                if not legacy_secret or set(claims) - {"workspace_id", "research_profile"}:
                    return None
                _, timestamp, nonce, signature = signature.split(".")
                claims.update(audience=self.audience, timestamp=timestamp, nonce=nonce)
                key = legacy_secret
            else:
                key = self._grant_key(claims)
            now = int(time.time())
            if not re.fullmatch(r"[0-9]{10}", claims["timestamp"]):
                return None
            issued = int(claims["timestamp"])
            nonce = claims["nonce"]
            if (
                not key
                or not now - 60 <= issued <= now + 5
                or not re.fullmatch(r"[a-f0-9]{32}", nonce)
                or not hmac.compare_digest(_mac(claims, key), signature)
            ):
                return None
        except (ValueError, KeyError):
            return None

        # Do not consume capacity for unauthenticated requests. Keep live
        # entries through the last admissible second, even under pressure.
        with self._lock:
            if len(self._seen) >= 8192:
                self._seen = {n: expiry for n, expiry in self._seen.items() if expiry >= now}
            if nonce in self._seen or len(self._seen) >= 8192:
                return None
            self._seen[nonce] = issued + 60
        return claims

    def _grant_key(self, claims: dict[str, str]) -> str | None:
        if claims.get("audience") != self.audience:
            return None
        grants = _GRANTS.validate_json(os.environ.get("AGENTHUB_MCP_CONTEXT_GRANTS", "[]"))
        matches = [
            grant
            for grant in grants
            if str(grant.workspace_id) == claims["workspace_id"]
            and str(grant.connection_id) == claims["connection_id"]
            and grant.audience == self.audience
            and grant.key_version == claims["key_version"]
        ]
        fields = set(claims) - {"timestamp", "nonce", "audience", "key_version", "connection_id"}
        if len(matches) != 1 or not fields <= set(matches[0].fields):
            return None
        key = matches[0].secret.get_secret_value()
        return key if len(key.strip()) >= 32 else None


def valid_oauth_token(token: str) -> bool:
    """Accept a raw bearer token, never a prefixed header or serialized grant."""
    return bool(re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token))


def auth_header_name(auth_type: McpAuthType, name: str | None) -> str:
    if auth_type is McpAuthType.CUSTOM_HEADER:
        # Only credential-shaped extension names. Exclude routing and platform headers.
        if (
            not name
            or len(name) > 64
            or not re.fullmatch(
                r"x-(?!(?:agenthub|forwarded|mcp|proxy|original|http)-)[a-z0-9-]+-(?:key|token)",
                name,
                re.I | re.ASCII,
            )
        ):
            raise ValueError("Invalid credential header")
        return name
    if name is not None:
        raise ValueError("Unexpected credential header")
    return "Authorization"
