"""Symmetric credential encryption backed by cryptography MultiFernet."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from datapilot.core.errors import ConfigurationError

SECRET_KEYS_ENV = "DATAPILOT_SECRET_KEYS"

__all__ = ["PasswordCipher", "SECRET_KEYS_ENV", "generate_fernet_key"]


def generate_fernet_key() -> str:
    """Generate a fresh URL-safe base64 Fernet master key."""
    return Fernet.generate_key().decode("ascii")


class PasswordCipher:
    """Encrypt, decrypt, and rotate warehouse credentials with key rotation support."""

    def __init__(self, keys: Sequence[str]) -> None:
        cleaned = [item.strip() for item in keys if item.strip()]
        if not cleaned:
            raise ConfigurationError(f"未配置加密主密钥，请设置环境变量 {SECRET_KEYS_ENV}")
        fernets: list[Fernet] = []
        for raw_key in cleaned:
            try:
                fernets.append(Fernet(raw_key.encode("ascii")))
            except (ValueError, TypeError, UnicodeEncodeError):
                raise ConfigurationError(f"{SECRET_KEYS_ENV} 包含非法的 Fernet 密钥格式") from None
        self._fernet = MultiFernet(fernets)

    @classmethod
    def from_env(
        cls,
        env_var: str = SECRET_KEYS_ENV,
        *,
        env: Mapping[str, str] | None = None,
    ) -> PasswordCipher:
        """Load comma-separated Fernet keys from the environment (primary key first)."""
        source = os.environ if env is None else env
        raw = source.get(env_var, "")
        return cls(raw.split(","))

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a credential string (including empty string) under the primary key."""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt ciphertext using any key in the configured keyring."""
        try:
            token = ciphertext.encode("ascii")
            return self._fernet.decrypt(token).decode("utf-8")
        except (InvalidToken, ValueError, TypeError, UnicodeEncodeError):
            raise ConfigurationError("无法解密数据源密码，请检查加密主密钥是否匹配") from None

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt ciphertext under the current primary key."""
        try:
            token = ciphertext.encode("ascii")
            return self._fernet.rotate(token).decode("ascii")
        except (InvalidToken, ValueError, TypeError, UnicodeEncodeError):
            raise ConfigurationError("无法轮换数据源密码，请检查加密主密钥是否包含旧密钥") from None
