"""OpenAI-compatible embedding client contract and boundary validation."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, Self, runtime_checkable
from urllib.parse import quote

from openai import AsyncOpenAI

from datapilot.core.contracts import EMBEDDING_DIMENSIONS
from datapilot.core.errors import ConfigurationError, DataPilotError

FLOAT16_MAX = 65504.0
FLOAT16_ZERO_THRESHOLD = 2.0**-25
DEFAULT_EMBED_BATCH_SIZE = 10
MAX_EMBED_BATCH_SIZE = 256
DEFAULT_EMBED_TIMEOUT_SEC = 30.0

EMBED_BASE_URL_ENV = "DATAPILOT_EMBED_BASE_URL"
EMBED_API_KEY_ENV = "DATAPILOT_EMBED_API_KEY"
EMBED_MODEL_ENV = "DATAPILOT_EMBED_MODEL"
EMBED_DIMENSIONS_ENV = "DATAPILOT_EMBED_DIMENSIONS"
EMBED_BATCH_SIZE_ENV = "DATAPILOT_EMBED_BATCH_SIZE"
EMBED_TIMEOUT_ENV = "DATAPILOT_EMBED_TIMEOUT_SEC"

__all__ = [
    "DEFAULT_EMBED_BATCH_SIZE",
    "DEFAULT_EMBED_TIMEOUT_SEC",
    "EMBEDDING_DIMENSIONS",
    "EMBED_API_KEY_ENV",
    "EMBED_BASE_URL_ENV",
    "EMBED_BATCH_SIZE_ENV",
    "EMBED_DIMENSIONS_ENV",
    "EMBED_MODEL_ENV",
    "EMBED_TIMEOUT_ENV",
    "EmbeddingClient",
    "EmbeddingConfig",
    "EmbeddingError",
    "OpenAIEmbeddingClient",
    "validate_embedding_vector",
]


class EmbeddingError(DataPilotError):
    """Raised when an external embedding API call fails or returns invalid vectors."""


def _parse_optional_int(raw: str, env_name: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ConfigurationError(f"环境变量 {env_name} 必须为整数，当前值: {raw!r}") from None


def _parse_optional_float(raw: str, env_name: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ConfigurationError(f"环境变量 {env_name} 必须为数字，当前值: {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigurationError(f"环境变量 {env_name} 必须为有限数字")
    return value


def validate_embedding_vector(
    vector: Sequence[Any],
    *,
    expected_dim: int = EMBEDDING_DIMENSIONS,
) -> list[float]:
    """Validate that an embedding vector matches dimension, float16 range, and non-zero rules."""
    if len(vector) != expected_dim:
        raise EmbeddingError(f"向量维度不匹配: 期望 {expected_dim} 维，实际返回 {len(vector)} 维")
    out: list[float] = []
    has_nonzero = False
    for raw_val in vector:
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise EmbeddingError(f"向量元素类型非法: {type(raw_val).__name__}")
        val = float(raw_val)
        if not math.isfinite(val):
            raise EmbeddingError("向量包含 NaN 或 Inf 非法数值")
        if abs(val) > FLOAT16_MAX:
            raise EmbeddingError(
                f"向量元素 {val} 超出 halfvec (float16) 安全范围 [-{FLOAT16_MAX}, {FLOAT16_MAX}]"
            )
        if abs(val) > FLOAT16_ZERO_THRESHOLD:
            has_nonzero = True
        out.append(val)
    if not has_nonzero:
        raise EmbeddingError("向量为全零向量或下溢为 float16 零向量，无法计算余弦相似度")
    return out


@dataclass(frozen=True, slots=True)
class EmbeddingConfig:
    """Validated runtime configuration for OpenAI-compatible embedding endpoints."""

    base_url: str
    api_key: str = field(repr=False)
    model: str
    dimensions: int | None = None
    batch_size: int = DEFAULT_EMBED_BATCH_SIZE
    timeout_sec: float = DEFAULT_EMBED_TIMEOUT_SEC

    def __post_init__(self) -> None:
        base_url = self.base_url.strip()
        api_key = self.api_key.strip()
        model = self.model.strip()
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ConfigurationError(
                f"{EMBED_BASE_URL_ENV} 必须为合法 http(s) URL，当前值: {self.base_url!r}"
            )
        if not api_key:
            raise ConfigurationError(f"{EMBED_API_KEY_ENV} 不能为空")
        if not model:
            raise ConfigurationError(f"{EMBED_MODEL_ENV} 不能为空")
        if self.dimensions is not None and self.dimensions != EMBEDDING_DIMENSIONS:
            raise ConfigurationError(
                f"{EMBED_DIMENSIONS_ENV} 必须为 {EMBEDDING_DIMENSIONS}（与 halfvec(1024) 列一致），"
                f"当前值: {self.dimensions}"
            )
        if not (1 <= self.batch_size <= MAX_EMBED_BATCH_SIZE):
            raise ConfigurationError(
                f"{EMBED_BATCH_SIZE_ENV} 必须在 1~{MAX_EMBED_BATCH_SIZE} 之间，"
                f"当前值: {self.batch_size}"
            )
        if not math.isfinite(self.timeout_sec) or self.timeout_sec <= 0:
            raise ConfigurationError(f"{EMBED_TIMEOUT_ENV} 必须大于 0，当前值: {self.timeout_sec}")
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "model", model)

    @classmethod
    def from_env(
        cls,
        *,
        required: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> EmbeddingConfig | None:
        """Load embedding configuration from environment variables.

        Returns None when unconfigured and required=False; fails fast on partial configuration.
        """
        source = os.environ if env is None else env
        base_url = source.get(EMBED_BASE_URL_ENV, "").strip()
        api_key = source.get(EMBED_API_KEY_ENV, "").strip()
        model = source.get(EMBED_MODEL_ENV, "").strip()
        dim_raw = source.get(EMBED_DIMENSIONS_ENV, "").strip()
        batch_raw = source.get(EMBED_BATCH_SIZE_ENV, "").strip()
        timeout_raw = source.get(EMBED_TIMEOUT_ENV, "").strip()

        any_set = any((base_url, api_key, model, dim_raw, batch_raw, timeout_raw))
        if not any_set:
            if required:
                raise ConfigurationError(
                    "未配置 Embedding 服务，请设置环境变量: "
                    f"{EMBED_BASE_URL_ENV}, {EMBED_API_KEY_ENV}, {EMBED_MODEL_ENV}"
                )
            return None

        missing = [
            name
            for name, value in (
                (EMBED_BASE_URL_ENV, base_url),
                (EMBED_API_KEY_ENV, api_key),
                (EMBED_MODEL_ENV, model),
            )
            if not value
        ]
        if missing:
            raise ConfigurationError(f"Embedding 配置不完整，缺少环境变量: {', '.join(missing)}")

        dimensions = _parse_optional_int(dim_raw, EMBED_DIMENSIONS_ENV) if dim_raw else None
        batch_size = (
            _parse_optional_int(batch_raw, EMBED_BATCH_SIZE_ENV)
            if batch_raw
            else DEFAULT_EMBED_BATCH_SIZE
        )
        timeout_sec = (
            _parse_optional_float(timeout_raw, EMBED_TIMEOUT_ENV)
            if timeout_raw
            else DEFAULT_EMBED_TIMEOUT_SEC
        )
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            dimensions=dimensions,
            batch_size=batch_size,
            timeout_sec=timeout_sec,
        )


@runtime_checkable
class EmbeddingClient(Protocol):
    """Minimal async protocol implemented by cloud, local, and test embedding clients."""

    @property
    def model_name(self) -> str:
        """Identifier of the active embedding model."""

    @property
    def dimensions(self) -> int:
        """Expected fixed vector dimension (1024)."""

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed an ordered sequence of non-empty texts into fixed-dimension vectors."""

    async def aclose(self) -> None:
        """Release underlying HTTP resources."""


class OpenAIEmbeddingClient:
    """Thin AsyncOpenAI wrapper supporting any OpenAI-compatible embedding provider."""

    def __init__(self, config: EmbeddingConfig, *, client: Any | None = None) -> None:
        self.__config = config
        self.__owns_client = client is None
        self.__client: Any = (
            client
            if client is not None
            else AsyncOpenAI(
                api_key=config.api_key,
                base_url=config.base_url,
                timeout=config.timeout_sec,
            )
        )

    @property
    def model_name(self) -> str:
        """Configured embedding model identifier."""
        return self.__config.model

    @property
    def dimensions(self) -> int:
        """Fixed target vector dimensionality (1024)."""
        return EMBEDDING_DIMENSIONS

    def __sanitize_error(self, message: str) -> str:
        sanitized = message
        api_key = self.__config.api_key
        if api_key:
            sanitized = sanitized.replace(api_key, "***")
            encoded_key = quote(api_key, safe="")
            if encoded_key and encoded_key != api_key:
                sanitized = sanitized.replace(encoded_key, "***")
        return sanitized

    async def __embed_batch(self, batch: list[str]) -> list[list[float]]:
        kwargs: dict[str, Any] = {
            "model": self.__config.model,
            "input": batch,
            "encoding_format": "float",
        }
        if self.__config.dimensions is not None:
            kwargs["dimensions"] = self.__config.dimensions

        try:
            response = await self.__client.embeddings.create(**kwargs)
        except Exception as exc:
            detail = self.__sanitize_error(str(exc))
            raise EmbeddingError(
                f"Embedding 接口调用失败 (model={self.__config.model}): {detail}"
            ) from None

        data = getattr(response, "data", None)
        if (
            not isinstance(data, Sequence)
            or isinstance(data, (str, bytes))
            or len(data) != len(batch)
        ):
            actual = (
                len(data)
                if isinstance(data, Sequence) and not isinstance(data, (str, bytes))
                else "invalid"
            )
            raise EmbeddingError(f"Embedding 返回条数不匹配: 期望 {len(batch)} 条，实际 {actual}")

        ordered: list[Any | None] = [None] * len(batch)
        for item in data:
            raw_idx = getattr(item, "index", None)
            # Proto3 JSON gateways (e.g. Google Gemini OpenAI-compat) omit default index=0.
            idx = 0 if raw_idx is None else raw_idx
            if (
                isinstance(idx, bool)
                or not isinstance(idx, int)
                or not (0 <= idx < len(batch))
                or ordered[idx] is not None
            ):
                raise EmbeddingError(f"Embedding 返回索引异常: {raw_idx!r}")
            ordered[idx] = item

        vectors: list[list[float]] = []
        for item in ordered:
            raw_vec = getattr(item, "embedding", None)
            if not isinstance(raw_vec, Sequence) or isinstance(raw_vec, (str, bytes)):
                raise EmbeddingError("Embedding 返回项缺少合法向量列表")
            vectors.append(validate_embedding_vector(raw_vec, expected_dim=EMBEDDING_DIMENSIONS))
        return vectors

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts in bounded batches and strictly validate returned 1024-dim vectors."""
        if not texts:
            return []
        cleaned: list[str] = []
        for idx, text in enumerate(texts):
            stripped = text.strip()
            if not stripped:
                raise ValueError(f"第 {idx} 条待嵌入文本为空")
            cleaned.append(stripped)

        results: list[list[float]] = []
        step = self.__config.batch_size
        for start in range(0, len(cleaned), step):
            batch = cleaned[start : start + step]
            results.extend(await self.__embed_batch(batch))
        return results

    async def aclose(self) -> None:
        """Close the internally owned AsyncOpenAI client."""
        if self.__owns_client:
            await self.__client.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
