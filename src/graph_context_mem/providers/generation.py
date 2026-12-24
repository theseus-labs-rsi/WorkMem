"""Injectable JSON generation; credentials and response bodies never enter errors."""
from __future__ import annotations
from graph_context_mem.common.runtime import required
from dataclasses import dataclass, field
import json
import os
import time
import threading
from typing import Any, Protocol
import httpx
from graph_context_mem.providers.embeddings import SlidingWindowRateLimiter, _estimate_tokens

DEFAULT_MAX_INPUT_CHARS = 256 * 1024

def input_char_limit(generator, requested=None):
    """Resolve a local budget without ever exceeding the model's input cap."""
    cap=getattr(getattr(generator,'config',None),'max_input_chars',DEFAULT_MAX_INPUT_CHARS)
    for value in (cap, requested):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError('Invalid model input character limit')
    return cap if requested is None else min(cap,requested)

def check_input_chars(system, prompt, limit):
    if len(system)+len(prompt)>limit:
        raise ValueError('Model input exceeds configured character limit')

class TextGenerator(Protocol):
    def generate_json(self, *, system: str, prompt: str) -> dict[str, Any]: ...

class GenerationParseError(RuntimeError):
    """Safe public error; selected response data is private recorder input only."""
    def __init__(self, code, field_path, *, http_response_body, message_content=None,
                 finish_reason=None, usage=None, json_decode_error=None):
        super().__init__('Invalid generation JSON response')
        self.code=code
        self.field_path=field_path
        self.private_diagnostic={'http_response_body':http_response_body,
            'message_content':message_content,'finish_reason':finish_reason,
            'usage':usage if usage is not None else {},'json_decode_error':json_decode_error}

def _parse_generation_response(response):
    # Explicitly select only JSON data; never retain the client, request or headers.
    diagnostic={'http_response_body':response.text,'message_content':None,
        'finish_reason':None,'usage':{},'json_decode_error':None}
    def fail(code,path,error=None):
        if isinstance(error,json.JSONDecodeError):
            diagnostic['json_decode_error']={'type':'JSONDecodeError','line':error.lineno,
                'column':error.colno,'position':error.pos}
        elif error is not None:
            diagnostic['json_decode_error']={'type':type(error).__name__}
        raise GenerationParseError(code,path,**diagnostic) from None
    try: envelope=response.json()
    except ValueError as error: fail('provider_json_decode','$',error)
    if not isinstance(envelope,dict): fail('provider_envelope_type','$')
    usage=envelope.get('usage')
    if isinstance(usage,dict):
        diagnostic['usage']={key:usage[key] for key in ('prompt_tokens','completion_tokens','total_tokens')
            if type(usage.get(key)) is int and usage[key]>=0}
    if 'choices' not in envelope: fail('missing_choices','choices')
    choices=envelope['choices']
    if not isinstance(choices,list) or not choices: fail('invalid_choices','choices')
    choice=choices[0]
    if not isinstance(choice,dict): fail('invalid_choice','choices[0]')
    if isinstance(choice.get('finish_reason'),str): diagnostic['finish_reason']=choice['finish_reason']
    if 'message' not in choice: fail('missing_message','choices[0].message')
    message=choice['message']
    if not isinstance(message,dict): fail('invalid_message','choices[0].message')
    path='choices[0].message.content'
    if 'content' not in message: fail('missing_content',path)
    content=message['content']
    diagnostic['message_content']=content
    if not isinstance(content,str): fail('invalid_content',path)
    try: payload=json.loads(content)
    except json.JSONDecodeError as error: fail('content_json_decode',path,error)
    if not isinstance(payload,dict): fail('content_non_object',path)
    return payload

def generation_model(stage=None, *, env=None):
    """Resolve a stage's model without needing credentials or changing limits."""
    environment = os.environ if env is None else env
    stages = ('node_summary', 'daily_replay', 'weekly_replay', 'monthly_replay', 'monthly_merge', 'query')
    if stage is not None and stage not in stages:
        raise ValueError('Unknown generation stage')
    if stage is not None:
        name = 'WORKMEM_' + stage.upper() + '_MODEL'
        if name in environment:
            model = environment[name].strip()
            if not model:
                raise ValueError(name + ' must not be blank')
            return model
    return required('WORKMEM_MODEL', environment)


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
    max_input_chars: int = DEFAULT_MAX_INPUT_CHARS

    def __post_init__(self):
        if self.max_attempts < 1 or self.timeout_seconds <= 0:
            raise ValueError('Invalid generation retry/timeout configuration')
        if any(type(value) is not int or value<1 for value in (self.requests_per_minute,
                self.tokens_per_minute,self.max_concurrency,self.max_output_tokens,self.max_input_chars)):
            raise ValueError('Invalid generation resource configuration')

    @classmethod
    def from_env(cls, stage=None):
        key = os.environ.get('WORKMEM_API_KEY', '').strip()
        if not key:
            raise ValueError('WORKMEM_API_KEY is required for generation requests')
        endpoint = 'WORKMEM_OPENAI_BASE_URL' if stage in (None, 'node_summary') else 'WORKMEM_ANTHROPIC_BASE_URL'
        return cls(required(endpoint).rstrip('/'), generation_model(stage), key,
            requests_per_minute=int(os.environ.get('WORKMEM_GENERATION_RPM','50000')),
            tokens_per_minute=int(os.environ.get('WORKMEM_GENERATION_TPM','10000000')),
            max_concurrency=int(os.environ.get('WORKMEM_GENERATION_CONCURRENCY','32')),
            max_output_tokens=int(os.environ.get('WORKMEM_GENERATION_MAX_OUTPUT_TOKENS','16384')),
            max_input_chars=int(os.environ.get('WORKMEM_GENERATION_MAX_INPUT_CHARS',str(DEFAULT_MAX_INPUT_CHARS))))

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
            'model': self.config.model,'max_output_tokens':self.config.max_output_tokens,
            'max_input_chars':self.config.max_input_chars,
            'generation_diagnostics':'parse-response-v1'}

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
        check_input_chars(system,prompt,self.config.max_input_chars)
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
                return _parse_generation_response(response)
            except httpx.TransportError:
                if attempt + 1 < self.config.max_attempts:
                    self.sleep(min(2 ** attempt, 8))
                    continue
                raise RuntimeError('Generation transport failure') from None
            except (ValueError, KeyError, IndexError, TypeError):
                raise RuntimeError('Invalid generation JSON response') from None


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.generation')
del _preserve_public_identity
