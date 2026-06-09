"""Embedding helpers for memory system.

Provides text embedding via OpenAI's API with caching and batching.
Gracefully degrades to None when the API key is missing or calls fail.
"""

from __future__ import annotations

import logging
import os
import struct
from collections.abc import Sequence

logger = logging.getLogger(__name__)

_client = None
_DIMENSIONS = 3072
_MODEL = "text-embedding-3-large"


def _get_client():
    """Lazy-init OpenAI client from OPENAI_API_KEY env var."""
    global _client
    if _client is not None:
        return _client
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    try:
        from openai import OpenAI
        _client = OpenAI(api_key=api_key, timeout=5.0)
        return _client
    except Exception:
        logger.debug("Failed to initialize OpenAI client", exc_info=True)
        return None


def vector_to_bytes(vec: list[float]) -> bytes:
    """Pack a float32 vector into bytes for SQLite BLOB storage."""
    return struct.pack(f"{len(vec)}f", *vec)


_embed_cache: dict[str, bytes] = {}


def embed_text(text: str) -> bytes | None:
    """Embed a single text string. Returns packed float32 bytes or None on failure."""
    if text in _embed_cache:
        return _embed_cache[text]
    client = _get_client()
    if client is None:
        return None
    try:
        resp = client.embeddings.create(
            input=text,
            model=_MODEL,
            dimensions=_DIMENSIONS,
        )
        vec = resp.data[0].embedding
        result = vector_to_bytes(vec)
        if len(_embed_cache) < 1024:
            _embed_cache[text] = result
        return result
    except Exception:
        logger.debug("embed_text failed", exc_info=True)
        return None


def embed_batch(texts: Sequence[str]) -> list[bytes | None]:
    """Embed a batch of texts (up to 2048 per call).

    Returns a list of packed float32 bytes (or None for failures),
    one per input text.
    """
    client = _get_client()
    if client is None:
        return [None] * len(texts)

    results: list[bytes | None] = [None] * len(texts)
    # Process in chunks of 100 (OpenAI has a total token limit per batch)
    for start in range(0, len(texts), 100):
        chunk = texts[start:start + 100]
        try:
            resp = client.embeddings.create(
                input=list(chunk),
                model=_MODEL,
                dimensions=_DIMENSIONS,
            )
            for item in resp.data:
                results[start + item.index] = vector_to_bytes(item.embedding)
        except Exception:
            logger.debug("embed_batch failed for chunk starting at %d", start, exc_info=True)
    return results
