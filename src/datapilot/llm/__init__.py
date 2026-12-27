"""Unified OpenAI-compatible client and four-role model router."""

from datapilot.llm.embedding import (
    DEFAULT_EMBED_BATCH_SIZE,
    DEFAULT_EMBED_TIMEOUT_SEC,
    EMBED_API_KEY_ENV,
    EMBED_BASE_URL_ENV,
    EMBED_BATCH_SIZE_ENV,
    EMBED_DIMENSIONS_ENV,
    EMBED_MODEL_ENV,
    EMBED_TIMEOUT_ENV,
    EMBEDDING_DIMENSIONS,
    EmbeddingClient,
    EmbeddingConfig,
    EmbeddingError,
    OpenAIEmbeddingClient,
    validate_embedding_vector,
)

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
