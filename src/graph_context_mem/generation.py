"""Injectable JSON generation; credentials and response bodies never enter errors."""
from __future__ import annotations
from dataclasses import dataclass, field
import json
import os
import time
import threading
from typing import Any, Protocol
import httpx
from .embeddings import SlidingWindowRateLimiter, _estimate_tokens

class TextGenerator(Protocol):
    def generate_json(self, *, system: str, prompt: str) -> dict[str, Any]: ...

@dataclass(frozen=True, slots=True)
class GenerationConfig:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 120.0
    max_attempts: int = 4
    requests_per_minute: int = 50000
    tokens_per_minute: int = 10000000
    max_concurrency: int = 32
    max_output_tokens: int = 16384

    def __post_init__(self):
        if self.max_attempts < 1 or self.timeout_seconds <= 0:
            raise ValueError('Invalid generation retry/timeout configuration')
        if any(type(value) is not int or value<1 for value in (self.requests_per_minute,
                self.tokens_per_minute,self.max_concurrency,self.max_output_tokens)):
            raise ValueError('Invalid generation resource configuration')

    @classmethod
    def from_env(cls):
        key = os.environ.get('ARK_API_KEY', '').strip()
        if not key:
            raise ValueError('ARK_API_KEY is required for generation requests')
        return cls(os.environ.get('ARK_OPENAI_BASE_URL', 'https://provider.invalid/api/v3').rstrip('/'), os.environ.get('ARK_GENERATION_MODEL', 'example-model'), key,
            requests_per_minute=int(os.environ.get('ARK_GENERATION_RPM','50000')),
            tokens_per_minute=int(os.environ.get('ARK_GENERATION_TPM','10000000')),
            max_concurrency=int(os.environ.get('ARK_GENERATION_CONCURRENCY','32')),
            max_output_tokens=int(os.environ.get('ARK_GENERATION_MAX_OUTPUT_TOKENS','16384')))

class OpenAICompatibleTextGenerator:
    def __init__(self, config: GenerationConfig, *, client=None, sleep=time.sleep, limiter=None):
        self.config = config
        self.client = client or httpx.Client(timeout=config.timeout_seconds,
            limits=httpx.Limits(max_connections=config.max_concurrency,max_keepalive_connections=config.max_concurrency))
        self.sleep = sleep
        self.limiter=limiter or SlidingWindowRateLimiter(config.requests_per_minute,config.tokens_per_minute)
        self._slots=threading.BoundedSemaphore(config.max_concurrency)
        self._stats_lock=threading.Lock()
        self._stats={'requests':0,'in_flight':0,'http_status_counts':{},'transport_failures':0,
            'request_seconds':0.,'prompt_tokens':0,'completion_tokens':0,'total_tokens':0}

    @property
    def cache_signature(self):
        return {'provider': 'openai-compatible-v1', 'base_url': self.config.base_url,
            'model': self.config.model,'max_output_tokens':self.config.max_output_tokens}

    def request_stats(self):
        """Metadata only: no prompts, responses, headers or provider error text."""
        with self._stats_lock:
            return {**self._stats,'http_status_counts':dict(self._stats['http_status_counts'])}

    def _post(self, system, prompt):
        with self._slots:
            self.limiter.acquire(_estimate_tokens([system,prompt])+self.config.max_output_tokens)
            start=time.monotonic()
            with self._stats_lock:
                self._stats['requests']+=1
                self._stats['in_flight']+=1
            try:
                response=self.client.post(self.config.base_url.rstrip('/')+'/chat/completions',
                    headers={'Authorization':'Bearer '+self.config.api_key},json={
                        'model':self.config.model,'messages':[{'role':'system','content':system},
                        {'role':'user','content':prompt}],'response_format':{'type':'json_object'},
                        'max_tokens':self.config.max_output_tokens},timeout=self.config.timeout_seconds)
                with self._stats_lock:
                    key=str(response.status_code)
                    self._stats['http_status_counts'][key]=self._stats['http_status_counts'].get(key,0)+1
                    try: usage=response.json().get('usage',{})
                    except (ValueError,AttributeError): usage={}
                    if isinstance(usage,dict):
                        for key in ('prompt_tokens','completion_tokens','total_tokens'):
                            value=usage.get(key)
                            if type(value) is int and value>=0: self._stats[key]+=value
                return response
            except httpx.TransportError:
                with self._stats_lock: self._stats['transport_failures']+=1
                raise
            finally:
                with self._stats_lock:
                    self._stats['in_flight']-=1
                    self._stats['request_seconds']+=time.monotonic()-start

    def generate_json(self, *, system, prompt):
        for attempt in range(self.config.max_attempts):
            try:
                response = self._post(system,prompt)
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
