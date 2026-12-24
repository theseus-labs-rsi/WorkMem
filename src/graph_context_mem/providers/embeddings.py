"""Embedding providers and request throttling for a multimodal embeddings API."""

from __future__ import annotations

from graph_context_mem.common.runtime import required
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import os
import threading
import time
from typing import Callable, Protocol, Sequence

import httpx


DEFAULT_EMBEDDING_RPM = 15_000
DEFAULT_EMBEDDING_TPM = 800_000
DEFAULT_EMBEDDING_MAX_INPUT_CHARS = 256 * 1024


class EmbeddingProvider(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


@dataclass(frozen=True, slots=True)
class EmbeddingConfig:
    api_key: str = field(repr=False)
    base_url: str = field(default_factory=lambda: required('WORKMEM_OPENAI_BASE_URL').rstrip('/'))
    model: str = field(default_factory=lambda: required('WORKMEM_EMBEDDING_MODEL'))
    timeout_seconds: float = 60.0
    max_retries: int = 3
    max_workers: int = 8
    requests_per_minute: int = DEFAULT_EMBEDDING_RPM
    tokens_per_minute: int = DEFAULT_EMBEDDING_TPM
    max_input_chars: int = DEFAULT_EMBEDDING_MAX_INPUT_CHARS

    def __post_init__(self) -> None:
        if type(self.max_input_chars) is not int or self.max_input_chars < 1:
            raise ValueError("Embedding max_input_chars must be a positive integer")

    @classmethod
    def from_env(cls) -> "EmbeddingConfig":
        api_key = os.environ.get("WORKMEM_API_KEY", "").strip()
        if not api_key:
            raise ValueError("WORKMEM_API_KEY is required for embedding requests")
        return cls(
            api_key=api_key,
            base_url=required("WORKMEM_OPENAI_BASE_URL").rstrip("/"),
            model=required("WORKMEM_EMBEDDING_MODEL"),
            max_workers=int(os.environ.get("WORKMEM_EMBEDDING_WORKERS", "8")),
            requests_per_minute=int(
                os.environ.get("WORKMEM_EMBEDDING_RPM", str(DEFAULT_EMBEDDING_RPM))
            ),
            tokens_per_minute=int(
                os.environ.get("WORKMEM_EMBEDDING_TPM", str(DEFAULT_EMBEDDING_TPM))
            ),
            max_input_chars=int(
                os.environ.get("WORKMEM_EMBEDDING_MAX_INPUT_CHARS", str(DEFAULT_EMBEDDING_MAX_INPUT_CHARS))
            ),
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
        self._lock = threading.Lock()

    def _purge(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= 60.0:
            self._events.popleft()

    def acquire(self, estimated_tokens: int) -> None:
        tokens = max(1, estimated_tokens)
        if tokens > self.tokens_per_minute:
            raise ValueError("A single embedding batch exceeds the configured TPM limit")
        with self._lock:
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
    total = 0
    for text in texts:
        non_ascii = sum(not character.isascii() for character in text)
        ascii_count = len(text) - non_ascii
        ascii_divisor = 2 if non_ascii else 4
        total += max(1, non_ascii + math.ceil(ascii_count / ascii_divisor))
    return max(1, total)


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

    def _check_input_chars(self, text: str) -> None:
        if len(text) > self.config.max_input_chars:
            raise ValueError("Embedding input exceeds configured character limit")

    def _post_text(self, text: str) -> list[float]:
        self._check_input_chars(text)
        estimated_tokens = _estimate_tokens([text])
        payload = {
            "model": self.config.model,
            "input": [{"type": "text", "text": text}],
            "encoding_format": "float",
        }
        response: httpx.Response | None = None
        for attempt in range(self.config.max_retries + 1):
            self._limiter.acquire(estimated_tokens)
            response = self._client.post("embeddings/multimodal", json=payload)
            if response.status_code < 400:
                break
            retryable = response.status_code == 429 or response.status_code >= 500
            if not retryable or attempt >= self.config.max_retries:
                raise RuntimeError(f"Embedding request failed with HTTP {response.status_code}")
            retry_after = response.headers.get("retry-after")
            if retry_after:
                delay = float(retry_after)
            elif response.status_code == 429:
                delay = 60.0
            else:
                delay = min(2.0**attempt, 30.0)
            self._sleeper(delay)

        assert response is not None
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            raise ValueError("Multimodal embedding response is missing the data object")
        vector = _normalize(data.get("embedding") or [])
        if not vector:
            raise ValueError("Embedding response contains an empty vector")
        return vector

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        clean = [str(text) for text in texts]
        for text in clean:
            self._check_input_chars(text)
        if self.config.max_workers <= 1 or len(clean) == 1:
            result = [self._post_text(text) for text in clean]
        else:
            with ThreadPoolExecutor(max_workers=min(self.config.max_workers, len(clean))) as executor:
                result = list(executor.map(self._post_text, clean))
        dimensions = {len(vector) for vector in result}
        if len(dimensions) != 1:
            raise ValueError("Embedding response contains inconsistent vector dimensions")
        return result


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.embeddings')
del _preserve_public_identity
