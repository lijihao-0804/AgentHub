"""Versioned provider credential encryption at rest."""

from __future__ import annotations

import base64
import hashlib
import os
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config.settings import DEVELOPMENT_ENVIRONMENTS, Settings, get_settings
from packages.model_gateway.models import ProviderCredential

CREDENTIAL_CIPHERTEXT_VERSION = 1


class CredentialEncryptionError(Exception):
    """Safe local error; never includes plaintext, ciphertext, or provider details."""


def _key(value: bytes) -> Fernet:
    """Fernet's permissive Base64 decoder alone does not validate key syntax."""
    try:
        if len(value) == 44:
            decoded = base64.urlsafe_b64decode(value)
            if len(decoded) == 32 and base64.urlsafe_b64encode(decoded) == value:
                return Fernet(value)
    except (TypeError, ValueError):
        pass
    raise CredentialEncryptionError("A canonical Fernet key is required.")


def _setting(value: object) -> str:
    unwrap = getattr(value, "get_secret_value", None)
    value = unwrap() if callable(unwrap) else value
    if not isinstance(value, str):
        raise CredentialEncryptionError("Credential encryption is not configured.")
    return value


def _local_cipher(passphrase: bytes, salt: bytes) -> Fernet:
    # Only local/test profiles support passphrases. Never derive production keys.
    if len(salt) != 16:
        raise ValueError
    key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(passphrase)
    return Fernet(base64.urlsafe_b64encode(key))


class ProviderCredentialCipher:
    """Write with the primary key, read with the active keyring. No implicit writes."""

    def __init__(self, key: bytes, *, previous_keys: tuple[bytes, ...] = ()) -> None:
        self._fernet = MultiFernet([_key(key), *(_key(old) for old in previous_keys)])
        self._local_password: bytes | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ProviderCredentialCipher:
        settings = settings or get_settings()
        local = settings.environment.lower() in DEVELOPMENT_ENVIRONMENTS
        configured = _setting(settings.credential_master_key or "")
        if not configured:
            if not local:
                raise CredentialEncryptionError("Credential encryption is not configured.")
            configured = "agenthub-local-credential-master-key"
        previous = getattr(settings, "credential_previous_master_keys", ())
        if not isinstance(previous, (tuple, list)):
            raise CredentialEncryptionError("Invalid previous key list.")
        old = tuple(_setting(item).encode("utf-8") for item in previous)
        raw = configured.encode("utf-8")
        try:
            return cls(raw, previous_keys=old)
        except CredentialEncryptionError:
            if not local or old or len(configured.strip()) < 16:
                raise
        # The original digest is read-only compatibility for existing local v1 data.
        cipher = cls(base64.urlsafe_b64encode(hashlib.sha256(raw).digest()))
        cipher._local_password = raw
        return cipher

    def encrypt(self, secret: str) -> str:
        if not isinstance(secret, str) or not secret:
            raise CredentialEncryptionError("Credential secret is invalid.")
        try:
            plain = secret.encode("utf-8")
            if self._local_password is not None:
                salt = os.urandom(16)
                token = _local_cipher(self._local_password, salt).encrypt(plain)
                prefix = f"v{CREDENTIAL_CIPHERTEXT_VERSION}:scrypt:{salt.hex()}:"
                return prefix + token.decode("ascii")
            token = self._fernet.encrypt(plain)
            return f"v{CREDENTIAL_CIPHERTEXT_VERSION}:{token.decode('ascii')}"
        except (UnicodeError, ValueError):
            raise CredentialEncryptionError("Credential encryption failed.") from None

    def decrypt(self, ciphertext: str) -> str:
        prefix = f"v{CREDENTIAL_CIPHERTEXT_VERSION}:"
        if not isinstance(ciphertext, str) or not ciphertext.startswith(prefix):
            raise CredentialEncryptionError("Credential ciphertext is invalid.")
        token = ciphertext[len(prefix) :]
        try:
            if self._local_password is not None and token.startswith("scrypt:"):
                _, salt, token = token.split(":", 2)
                cipher = _local_cipher(self._local_password, bytes.fromhex(salt))
                return cipher.decrypt(token.encode("ascii")).decode("utf-8")
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError):
            raise CredentialEncryptionError(
                "Credential ciphertext could not be decrypted."
            ) from None

    def rotate(self, ciphertext: str) -> str:
        """Rewrap under the primary key. The owner must explicitly persist the result."""
        return self.encrypt(self.decrypt(ciphertext))


def encrypt_provider_credential_secret(
    credential: ProviderCredential,
    secret: str,
    *,
    cipher: ProviderCredentialCipher,
) -> None:
    """Apply an explicit encrypted-at-rest write for create or secret rotation."""

    credential.secret_ciphertext = cipher.encrypt(secret)
    credential.secret_version = CREDENTIAL_CIPHERTEXT_VERSION
    credential.secret = None


async def encrypt_legacy_provider_credential(
    session: AsyncSession,
    credential_id: UUID,
    *,
    cipher: ProviderCredentialCipher,
) -> None:
    """Explicitly migrate one legacy plaintext row; never run implicitly."""

    credential = await session.get(ProviderCredential, credential_id)
    if credential is None or credential.secret is None or credential.secret_ciphertext is not None:
        raise CredentialEncryptionError("Legacy provider credential is unavailable.")
    encrypt_provider_credential_secret(credential, credential.secret, cipher=cipher)
    await session.commit()


__all__ = [
    "CREDENTIAL_CIPHERTEXT_VERSION",
    "CredentialEncryptionError",
    "ProviderCredentialCipher",
    "encrypt_provider_credential_secret",
    "encrypt_legacy_provider_credential",
]
