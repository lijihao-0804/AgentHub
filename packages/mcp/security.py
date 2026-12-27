"""Secret protection and outbound target policy for remote MCP connections.

Two concerns live here because they guard the same boundary: what AgentHub
stores on behalf of a remote server (its bearer token) and what AgentHub is
willing to connect to on a user's instruction (its address).

Nothing in this module raises an exception carrying a URL, a host, or a
secret. Failures are reported as stable codes so they can be surfaced to a
caller, logged, and asserted in tests without any of them leaking.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import os
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from packages.core.config.settings import DEVELOPMENT_ENVIRONMENTS, Settings, get_settings
from packages.core.network_address import is_strict_global_address

MCP_SECRET_CIPHERTEXT_VERSION = 1

MAX_ENDPOINT_URL_LENGTH = 2048
ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_PORTS = {"http": 80, "https": 443}

ENDPOINT_INVALID = "MCP_ENDPOINT_INVALID"
TARGET_FORBIDDEN = "MCP_TARGET_FORBIDDEN"
DNS_FAILED = "MCP_DNS_FAILED"

Resolver = Callable[[str, int], Awaitable[tuple[str, ...]]]


class McpSecretError(Exception):
    """Safe local error; never includes the plaintext token or its ciphertext."""


class McpTargetError(Exception):
    """An outbound target was refused. Carries only a stable failure code."""

    def __init__(self, failure_code: str) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True)
class McpEndpoint:
    """A syntactically valid MCP endpoint, not yet checked against DNS."""

    url: str
    scheme: str
    host: str
    port: int


_LOCAL_DEFAULT = b"agenthub-local-credential-master-key"
_KEY_ERROR = "MCP secret encryption is not configured."


def _setting_bytes(value: object) -> bytes:
    unwrap = getattr(value, "get_secret_value", None)
    raw = unwrap() if callable(unwrap) else value
    if isinstance(raw, str) and raw.strip():
        try:
            return raw.encode("utf-8")
        except UnicodeError:
            pass
    raise McpSecretError(_KEY_ERROR)


def _canonical_key(raw: bytes) -> bytes:
    # Fernet accepts noncanonical Base64. Require exactly one serialization
    # per key so duplicate and retirement checks compare actual key material.
    if isinstance(raw, bytes) and len(raw) == 44:
        try:
            decoded = base64.urlsafe_b64decode(raw)
            if len(decoded) == 32 and base64.urlsafe_b64encode(decoded) == raw:
                return decoded
        except ValueError:
            pass
    raise McpSecretError(_KEY_ERROR)


def _local_cipher(password: bytes, salt: bytes) -> Fernet:
    if len(salt) != 16:
        raise ValueError
    key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(password)
    return Fernet(base64.urlsafe_b64encode(key))


class McpSecretCipher:
    """MCP owns its v1 envelope, independently of provider credentials.

    Only the current key encrypts. Reading old ciphertext never updates a
    connection, its audit fields or its credential version.
    """

    def __init__(self, key: bytes, *, previous_keys: tuple[bytes, ...] = ()) -> None:
        if not isinstance(previous_keys, (list, tuple)) or len(previous_keys) > 7:
            raise McpSecretError(_KEY_ERROR)
        keys = (key, *previous_keys)
        for candidate in keys:
            _canonical_key(candidate)
        if len(set(keys)) != len(keys):
            raise McpSecretError(_KEY_ERROR)
        self._fernet = MultiFernet([Fernet(candidate) for candidate in keys])
        self._local_passwords: tuple[bytes, ...] = ()
        self._write_password: bytes | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> McpSecretCipher:
        settings = settings or get_settings()
        local = settings.environment.lower() in DEVELOPMENT_ENVIRONMENTS
        configured = settings.credential_master_key
        if local and configured in (None, ""):
            configured = _LOCAL_DEFAULT.decode("ascii")
        previous = getattr(settings, "credential_previous_master_keys", ())
        if not isinstance(previous, (tuple, list)) or len(previous) > 7:
            raise McpSecretError(_KEY_ERROR)
        raw = tuple(_setting_bytes(item) for item in (configured, *previous))
        if not local:
            jwt = getattr(settings, "auth_jwt_secret", None)
            if jwt and _setting_bytes(jwt) in raw:
                raise McpSecretError(_KEY_ERROR)
            for key in raw:
                material = _canonical_key(key)
                # Refuse obvious repeated placeholders and the public local
                # default even when encoded as a syntactically valid key.
                if material == hashlib.sha256(_LOCAL_DEFAULT).digest() or any(
                    material == material[:n] * (32 // n) for n in (1, 2, 4, 8, 16)
                ):
                    raise McpSecretError(_KEY_ERROR)
            return cls(raw[0], previous_keys=raw[1:])

        # Old local v1 accepted arbitrary passphrases (including the bundled
        # development fixtures). Keep the old digest for reads only. The first
        # password, if it is the active key, writes salted scrypt envelopes.
        keys: list[bytes] = []
        passwords: list[bytes] = []
        for key in raw:
            try:
                decoded = base64.urlsafe_b64decode(key.decode("ascii"))
            except (UnicodeError, ValueError):
                decoded = b""
            if len(decoded) != 32:
                passwords.append(key)
                decoded = hashlib.sha256(key).digest()
            keys.append(base64.urlsafe_b64encode(decoded))
        cipher = cls(keys[0], previous_keys=tuple(keys[1:]))
        cipher._local_passwords = tuple(passwords)
        if raw[0] in passwords:
            cipher._write_password = raw[0]
        return cipher

    def encrypt(self, secret: str) -> str:
        if not isinstance(secret, str) or not secret:
            raise McpSecretError("MCP secret is invalid.")
        try:
            plain = secret.encode("utf-8")
            prefix = f"v{MCP_SECRET_CIPHERTEXT_VERSION}:"
            if self._write_password is not None:
                salt = os.urandom(16)
                token = _local_cipher(self._write_password, salt).encrypt(plain)
                return f"{prefix}scrypt:{salt.hex()}:{token.decode('ascii')}"
            return prefix + self._fernet.encrypt(plain).decode("ascii")
        except (UnicodeError, ValueError):
            raise McpSecretError("MCP secret encryption failed.") from None

    def decrypt(self, ciphertext: str) -> str:
        prefix = f"v{MCP_SECRET_CIPHERTEXT_VERSION}:"
        if not isinstance(ciphertext, str) or not ciphertext.startswith(prefix):
            raise McpSecretError("MCP secret ciphertext is invalid.")
        token = ciphertext[len(prefix) :]
        try:
            if token.startswith("scrypt:"):
                _, salt_hex, body = token.split(":", 2)
                if len(salt_hex) != 32 or not self._local_passwords:
                    raise InvalidToken
                salt = bytes.fromhex(salt_hex)
                for password in self._local_passwords:
                    try:
                        plain = _local_cipher(password, salt).decrypt(body.encode("ascii"))
                        return plain.decode("utf-8")
                    except InvalidToken:
                        continue
                raise InvalidToken
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError):
            raise McpSecretError("MCP secret ciphertext could not be decrypted.") from None

    def rotate(self, ciphertext: str) -> str:
        """Explicitly rewrap one value. Persistence belongs to the connection owner."""
        return self.encrypt(self.decrypt(ciphertext))


def parse_endpoint_url(raw: str) -> McpEndpoint:
    """Validate endpoint shape without touching the network.

    Runs at create time so a malformed or unsupported endpoint is rejected
    before a row exists, and again inside the transport guard so that any URL
    the SDK derives from it is held to the same rule.
    """

    if not isinstance(raw, str):
        raise McpTargetError(ENDPOINT_INVALID)
    candidate = raw.strip()
    if not candidate or len(candidate) > MAX_ENDPOINT_URL_LENGTH:
        raise McpTargetError(ENDPOINT_INVALID)
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise McpTargetError(ENDPOINT_INVALID) from exc
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise McpTargetError(ENDPOINT_INVALID)
    # Credentials in the URL would be a second, unmanaged way to authenticate,
    # and one that ends up in logs and redirects. Connections carry their token
    # in an encrypted column or not at all.
    if parts.username or parts.password:
        raise McpTargetError(ENDPOINT_INVALID)
    try:
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise McpTargetError(ENDPOINT_INVALID) from exc
    if not host:
        raise McpTargetError(ENDPOINT_INVALID)
    scheme = parts.scheme.lower()
    resolved_port = port if port is not None else DEFAULT_PORTS[scheme]
    if resolved_port <= 0 or resolved_port > 65_535:
        raise McpTargetError(ENDPOINT_INVALID)
    return McpEndpoint(url=candidate, scheme=scheme, host=host, port=resolved_port)


def is_forbidden_address(value: str) -> bool:
    """True when an address must never be reached on a user's instruction."""

    try:
        # getaddrinfo returns scoped literals such as "fe80::1%eth0" for
        # link-local results; the zone index is not part of the address.
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except (AttributeError, TypeError, ValueError):
        # An address we cannot parse is an address we cannot vouch for.
        return True
    return not is_strict_global_address(address)


async def _default_resolver(host: str, port: int) -> tuple[str, ...]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(str(info[4][0]) for info in infos)


async def authorize_endpoint(
    endpoint: McpEndpoint,
    *,
    allow_private_targets: bool,
    resolver: Resolver | None = None,
) -> tuple[str, ...]:
    """Resolve an endpoint and decide whether AgentHub may connect to it.

    Every address the name resolves to has to pass. A host that answers with
    one public and one private record is rejected outright: accepting it would
    mean the decision was made by whichever record the connection happened to
    pick, which is exactly the property a rebinding attack relies on.
    """

    resolve = resolver or _default_resolver
    try:
        addresses = await resolve(endpoint.host, endpoint.port)
    except (OSError, socket.gaierror, UnicodeError) as exc:
        raise McpTargetError(DNS_FAILED) from exc
    if not addresses:
        raise McpTargetError(DNS_FAILED)
    if allow_private_targets:
        # The operator has taken responsibility for where this points. The
        # scheme restriction above still stands: opting into a local MCP demo
        # server is not opting into arbitrary URI schemes.
        return tuple(addresses)
    for address in addresses:
        if is_forbidden_address(address):
            raise McpTargetError(TARGET_FORBIDDEN)
    return tuple(addresses)


def authorize_peer_address(value: str | None, *, allow_private_targets: bool) -> None:
    """Re-check the address a connection actually landed on.

    The pre-flight check inspects DNS answers; this one inspects the socket.
    Between the two there is a window in which a name can start resolving
    somewhere else. A missing peer cannot be verified and is therefore always
    refused, including when private targets were explicitly allowed.
    """

    if value is None:
        raise McpTargetError(TARGET_FORBIDDEN)
    if allow_private_targets:
        return
    if is_forbidden_address(value):
        raise McpTargetError(TARGET_FORBIDDEN)


__all__ = [
    "ALLOWED_SCHEMES",
    "DNS_FAILED",
    "ENDPOINT_INVALID",
    "MCP_SECRET_CIPHERTEXT_VERSION",
    "MAX_ENDPOINT_URL_LENGTH",
    "TARGET_FORBIDDEN",
    "McpEndpoint",
    "McpSecretCipher",
    "McpSecretError",
    "McpTargetError",
    "authorize_endpoint",
    "authorize_peer_address",
    "is_forbidden_address",
    "parse_endpoint_url",
]
