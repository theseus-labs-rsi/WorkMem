"""Embedding providers and request throttling for the Ark OpenAI-compatible API."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import os
import time
from typing import Callable, Protocol, Sequence

import httpx


DEFAULT_EMBEDDING_BASE_URL = "https://provider.invalid/api/v3"
DEFAULT_EMBEDDING_MODEL = "example-model"
DEFAULT_EMBEDDING_RPM = 15_000
DEFAULT_EMBEDDING_TPM = 800_000


class EmbeddingProvider(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


@dataclass(frozen=True, slots=True)
class EmbeddingConfig:
    api_key: str
    base_url: str = DEFAULT_EMBEDDING_BASE_URL
    model: str = DEFAULT_EMBEDDING_MODEL
    timeout_seconds: float = 60.0
    max_retries: int = 3
    batch_size: int = 64
    requests_per_minute: int = DEFAULT_EMBEDDING_RPM
    tokens_per_minute: int = DEFAULT_EMBEDDING_TPM

    @classmethod
    def from_env(cls) -> "EmbeddingConfig":
        api_key = os.environ.get("ARK_API_KEY", "").strip()
        if not api_key:
            raise ValueError("ARK_API_KEY is required for embedding requests")
        return cls(
            api_key=api_key,
            base_url=os.environ.get("ARK_OPENAI_BASE_URL", DEFAULT_EMBEDDING_BASE_URL).rstrip("/"),
            model=os.environ.get("ARK_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
        )


class SlidingWindowRateLimiter:
    """Bound requests and approximate input tokens over a rolling minute."""

    def __init__(
        self,
        requests_per_minute: int,
        tokens_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if requests_per_minute < 1 or tokens_per_minute < 1:
            raise ValueError("Rate limits must be positive")
        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self._clock = clock
        self._sleeper = sleeper
        self._events: deque[tuple[float, int]] = deque()

    def _purge(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= 60.0:
            self._events.popleft()

    def acquire(self, estimated_tokens: int) -> None:
        tokens = max(1, estimated_tokens)
        if tokens > self.tokens_per_minute:
            raise ValueError("A single embedding batch exceeds the configured TPM limit")
        while True:
            now = self._clock()
            self._purge(now)
            token_total = sum(event_tokens for _, event_tokens in self._events)
            request_full = len(self._events) >= self.requests_per_minute
            token_full = token_total + tokens > self.tokens_per_minute
            if not request_full and not token_full:
                self._events.append((now, tokens))
                return
            wait_seconds = max(0.0, 60.0 - (now - self._events[0][0]))
            self._sleeper(wait_seconds)


def _estimate_tokens(texts: Sequence[str]) -> int:
    return max(1, sum(max(1, math.ceil(len(text) / 4)) for text in texts))


def _normalize(vector: Sequence[float]) -> list[float]:
    values = [float(value) for value in vector]
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:
        return values
    return [value / norm for value in values]


class OpenAICompatibleEmbeddingProvider:
    def __init__(
        self,
        config: EmbeddingConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self.config = config
        self._sleeper = sleeper
        self._client = httpx.Client(
            base_url=config.base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {config.api_key}"},
            timeout=config.timeout_seconds,
            transport=transport,
        )
        self._limiter = limiter or SlidingWindowRateLimiter(
            requests_per_minute=config.requests_per_minute,
            tokens_per_minute=config.tokens_per_minute,
            sleeper=sleeper,
        )

    def close(self) -> None:
        self._client.close()

    def _post_batch(self, texts: Sequence[str]) -> list[list[float]]:
        self._limiter.acquire(_estimate_tokens(texts))
        payload = {"model": self.config.model, "input": list(texts), "encoding_format": "float"}
        response: httpx.Response | None = None
        for attempt in range(self.config.max_retries + 1):
            response = self._client.post("embeddings", json=payload)
            if response.status_code < 400:
                break
            retryable = response.status_code == 429 or response.status_code >= 500
            if not retryable or attempt >= self.config.max_retries:
                raise RuntimeError(f"Embedding request failed with HTTP {response.status_code}")
            retry_after = response.headers.get("retry-after")
            delay = float(retry_after) if retry_after else min(2.0**attempt, 30.0)
            self._sleeper(delay)

        assert response is not None
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("Embedding response length does not match input length")
        ordered = sorted(data, key=lambda item: int(item.get("index", -1)))
        vectors = [_normalize(item.get("embedding") or []) for item in ordered]
        if not vectors or any(not vector for vector in vectors):
            raise ValueError("Embedding response contains an empty vector")
        dimensions = {len(vector) for vector in vectors}
        if len(dimensions) != 1:
            raise ValueError("Embedding response contains inconsistent vector dimensions")
        return vectors

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        clean = [str(text) for text in texts]
        result: list[list[float]] = []
        for offset in range(0, len(clean), self.config.batch_size):
            result.extend(self._post_batch(clean[offset : offset + self.config.batch_size]))
        return result
