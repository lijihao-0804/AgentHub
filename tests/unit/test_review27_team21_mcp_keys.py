"""Synthetic MCP key lifecycle. No database, environment secrets or service calls."""

import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from packages.mcp.security import McpSecretCipher, McpSecretError
from packages.mcp.service import McpConnectionService
from tests.support.settings import declared_settings


def config(active, *old, environment="production"):
    return SimpleNamespace(
        environment=environment,
        testing=True,
        credential_master_key=active,
        credential_previous_master_keys=tuple(SecretStr(k) for k in old),
    )


def legacy_token(key):
    return "v1:" + Fernet(key).encrypt(b"synthetic-value").decode("ascii")


def test_keyring_compatible_with_settings_and_v1_and_explicit_retirement():
    first, second, active = (Fernet.generate_key() for _ in range(3))
    settings = declared_settings(
        environment="production",
        auth_jwt_secret="fixture-only-" * 4,
        credential_master_key=active.decode(),
        credential_previous_master_keys=(second.decode(), first.decode()),
    )
    settings.validate_service_keys()
    ring = McpSecretCipher.from_settings(settings)
    current = McpSecretCipher(active)
    service = McpConnectionService(settings=settings, adapter=Mock())
    for old in (first, second):
        original = legacy_token(old)
        row = SimpleNamespace(secret_ciphertext=original)
        assert service._decrypt(row.secret_ciphertext) == "synthetic-value"
        assert ring.decrypt(original) == "synthetic-value"
        rotated = ring.rotate(original)
        assert row.secret_ciphertext == original
        assert rotated.startswith("v1:") and rotated != original
        assert current.decrypt(rotated) == "synthetic-value"
        with pytest.raises(McpSecretError):
            current.decrypt(original)
        with pytest.raises(InvalidToken):
            Fernet(old).decrypt(rotated[3:].encode("ascii"))
    assert current.decrypt(service._encrypt("new")) == "new"
    assert current.decrypt(ring.encrypt("another")) == "another"


def test_constructor_and_secret_wrappers_interoperate():
    active, old = Fernet.generate_key(), Fernet.generate_key()
    direct = McpSecretCipher(active, previous_keys=(old,))
    ring = McpSecretCipher.from_settings(config(SecretStr(active.decode()), old.decode()))
    assert ring.decrypt(legacy_token(old)) == "synthetic-value"
    assert direct.decrypt(ring.rotate(legacy_token(old))) == "synthetic-value"
    assert Fernet(active).decrypt(direct.encrypt("new")[3:].encode("ascii")) == b"new"


@pytest.mark.parametrize("password", [None, "integration-key", "local-fixture-password"])
def test_read_local_legacy_and_salted_values_through_rotation(password):
    old = password or "agenthub-local-credential-master-key"
    old_key = base64.urlsafe_b64encode(hashlib.sha256(old.encode()).digest())
    previous = legacy_token(old_key)
    cfg = config(password, environment="local")
    local = McpSecretCipher.from_settings(cfg)
    assert local.decrypt(previous) == "synthetic-value"
    one, two = local.rotate(previous), local.encrypt("synthetic-value")
    assert one.startswith("v1:scrypt:")
    assert one.split(":")[2] != two.split(":")[2]
    assert McpSecretCipher.from_settings(cfg).decrypt(one) == "synthetic-value"
    active = Fernet.generate_key()
    ring = McpSecretCipher.from_settings(config(active.decode(), old, environment="dev"))
    for original in (previous, one):
        assert McpSecretCipher(active).decrypt(ring.rotate(original)) == "synthetic-value"
    with pytest.raises(McpSecretError):
        McpSecretCipher(active).decrypt(one)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "short",
        "local-fixture-passphrase",
        "x" * 44,
        base64.urlsafe_b64encode(bytes(32)).decode(),
        base64.urlsafe_b64encode(
            hashlib.sha256(b"agenthub-local-credential-master-key").digest()
        ).decode(),
    ],
)
def test_nonlocal_rejects_invalid_or_placeholder_material_without_echo(bad):
    active = Fernet.generate_key().decode()
    for cfg in (config(bad), config(active, bad or "")):
        with pytest.raises(McpSecretError) as error:
            McpSecretCipher.from_settings(cfg)
        assert str(error.value) == "MCP secret encryption is not configured."


def test_nonlocal_checks_entire_keyring_even_when_service_bootstrap_is_skipped():
    active, other = (Fernet.generate_key().decode() for _ in range(2))
    same_jwt = config(active, other)
    same_jwt.auth_jwt_secret = other
    too_many = config(active, *(Fernet.generate_key().decode() for _ in range(8)))
    for cfg in (
        config(" " + active),
        config(active, other.rstrip("=")),
        config(active, active),
        config(active, other, other),
        same_jwt,
        too_many,
    ):
        with pytest.raises(McpSecretError):
            McpSecretCipher.from_settings(cfg)


@pytest.mark.parametrize("bad", ["v2:fixture", "v1:scrypt:invalid", "v1:scrypt:01:fixture"])
def test_explicit_rotation_does_not_relabel_invalid_values(bad):
    cipher = McpSecretCipher.from_settings(config(None, environment="test"))
    with pytest.raises(McpSecretError) as error:
        cipher.rotate(bad)
    assert bad not in str(error.value)
