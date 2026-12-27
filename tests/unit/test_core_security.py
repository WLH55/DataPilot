"""Unit tests for MultiFernet credential encryption and key rotation."""

from __future__ import annotations

import pytest

from datapilot.core.errors import ConfigurationError
from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key


def test_encrypt_decrypt_roundtrip_including_empty_and_unicode() -> None:
    key = generate_fernet_key()
    cipher = PasswordCipher([key])

    for sample in ("", "ro_pass_123!@#", "中文密码-2026"):
        token = cipher.encrypt(sample)
        assert token != sample
        assert token != ""
        assert cipher.decrypt(token) == sample


def test_multi_key_rotation_decrypts_old_and_rotates_to_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_key = generate_fernet_key()
    new_key = generate_fernet_key()

    old_cipher = PasswordCipher([old_key])
    old_token = old_cipher.encrypt("doris-ro-secret")

    monkeypatch.setenv(SECRET_KEYS_ENV, f" {new_key} , , {old_key} ")
    ring = PasswordCipher.from_env()
    assert ring.decrypt(old_token) == "doris-ro-secret"

    rotated = ring.rotate(old_token)
    assert rotated != old_token

    new_only = PasswordCipher([new_key])
    assert new_only.decrypt(rotated) == "doris-ro-secret"
    with pytest.raises(ConfigurationError):
        new_only.decrypt(old_token)


def test_missing_or_invalid_keys_fail_closed_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SECRET_KEYS_ENV, raising=False)
    with pytest.raises(ConfigurationError, match=SECRET_KEYS_ENV):
        PasswordCipher.from_env()

    monkeypatch.setenv(SECRET_KEYS_ENV, " ,  ")
    with pytest.raises(ConfigurationError):
        PasswordCipher.from_env()

    bad_key = "not-a-valid-fernet-key-secret-value"
    monkeypatch.setenv(SECRET_KEYS_ENV, bad_key)
    with pytest.raises(ConfigurationError) as exc_info:
        PasswordCipher.from_env()
    assert bad_key not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_decrypt_and_rotate_failure_do_not_leak_ciphertext() -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    other_cipher = PasswordCipher([generate_fernet_key()])
    foreign_token = other_cipher.encrypt("sensitive-db-pass")

    with pytest.raises(ConfigurationError) as decrypt_exc:
        cipher.decrypt(foreign_token)
    assert foreign_token not in str(decrypt_exc.value)
    assert "sensitive-db-pass" not in str(decrypt_exc.value)
    assert decrypt_exc.value.__cause__ is None

    with pytest.raises(ConfigurationError) as rotate_exc:
        cipher.rotate("not-even-valid-token")
    assert "not-even-valid-token" not in str(rotate_exc.value)
    assert rotate_exc.value.__cause__ is None
