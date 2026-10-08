"""Injectable JSON generation; credentials and response bodies never enter errors."""
from __future__ import annotations
from dataclasses import dataclass, field
import json
import os
import time
from typing import Any, Protocol
import httpx

class TextGenerator(Protocol):
    def generate_json(self, *, system: str, prompt: str) -> dict[str, Any]: ...

@dataclass(frozen=True, slots=True)
class GenerationConfig:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 120.0
    max_attempts: int = 4

    def __post_init__(self):
        if self.max_attempts < 1 or self.timeout_seconds <= 0:
            raise ValueError('Invalid generation retry/timeout configuration')

    @classmethod
    def from_env(cls):
        key = os.environ.get('ARK_API_KEY', '').strip()
        if not key:
            raise ValueError('ARK_API_KEY is required for generation requests')
        return cls(os.environ.get('ARK_OPENAI_BASE_URL', 'https://provider.invalid/api/v3').rstrip('/'), os.environ.get('ARK_GENERATION_MODEL', 'example-model'), key)

class OpenAICompatibleTextGenerator:
    def __init__(self, config: GenerationConfig, *, client=None, sleep=time.sleep):
        self.config = config
        self.client = client or httpx.Client(timeout=config.timeout_seconds)
        self.sleep = sleep

    @property
    def cache_signature(self):
        return {'provider': 'openai-compatible-v1', 'base_url': self.config.base_url, 'model': self.config.model}

    def generate_json(self, *, system, prompt):
        for attempt in range(self.config.max_attempts):
            try:
                response = self.client.post(self.config.base_url.rstrip('/') + '/chat/completions', headers={'Authorization': 'Bearer ' + self.config.api_key}, json={'model': self.config.model, 'messages': [{'role':'system','content':system}, {'role':'user','content':prompt}], 'response_format': {'type':'json_object'}}, timeout=self.config.timeout_seconds)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt + 1 < self.config.max_attempts:
                        self.sleep(min(2 ** attempt, 8))
                        continue
                    raise RuntimeError('Generation retry limit reached')
                if response.is_error:
                    raise RuntimeError('Generation request rejected')
                payload = json.loads(response.json()['choices'][0]['message']['content'])
                if not isinstance(payload, dict):
                    raise ValueError()
                return payload
            except httpx.TransportError:
                if attempt + 1 < self.config.max_attempts:
                    self.sleep(min(2 ** attempt, 8))
                    continue
                raise RuntimeError('Generation transport failure') from None
            except (ValueError, KeyError, IndexError, TypeError):
                raise RuntimeError('Invalid generation JSON response') from None
