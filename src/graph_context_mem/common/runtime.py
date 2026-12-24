"""Resolve deployment settings only when the corresponding feature is used."""
import os
from pathlib import Path


def required(name, env=None):
    env = os.environ if env is None else env
    value = env.get(name, '').strip()
    if not value and name in ('WORKMEM_OPENAI_BASE_URL', 'WORKMEM_ANTHROPIC_BASE_URL'):
        value = env.get('WORKMEM_BASE_URL', '').strip()
        if not value:
            raise ValueError(f'{name} or WORKMEM_BASE_URL is required')
    if not value:
        raise ValueError(f'{name} is required')
    return value


def resolve_agent_path(path=None, env=None, *, daily=False):
    env = os.environ if env is None else env
    if not path and daily:
        path = env.get('GRAPH_CONTEXT_DAILY_AGENT_PATH', '').strip()
    from graph_context_mem.common.paths import PROJECT_ROOT
    runner = path or env.get('GRAPH_CONTEXT_AGENT_PATH', '').strip() or PROJECT_ROOT / 'agent' / 'run.mjs'
    return Path(runner).expanduser().resolve()


def runner_environment(env, *, query=False):
    """Do not forward unrelated service credentials to Node or its children."""
    keys = {
        'PATH', 'LANG', 'LC_ALL', 'TZ', 'TMP', 'TEMP', 'TMPDIR', 'SSL_CERT_FILE',
        'NODE_EXTRA_CA_CERTS', 'WORKMEM_API_KEY', 'CLAUDE_CODE_MAX_OUTPUT_TOKENS',
        'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
        'ANTHROPIC_DEFAULT_SONNET_MODEL', 'PYTHONDONTWRITEBYTECODE',
    }
    if query:
        keys.update({
            'MAX_MCP_OUTPUT_TOKENS', 'GRAPH_CONTEXT_VECTOR_INDEX', 'GRAPH_CONTEXT_FINAL_STORE',
            'GRAPH_CONTEXT_TOOL_MAX_BYTES', 'WORKMEM_OPENAI_BASE_URL', 'WORKMEM_EMBEDDING_MODEL',
            'WORKMEM_EMBEDDING_MAX_INPUT_CHARS', 'WORKMEM_GENERATION_MAX_INPUT_CHARS',
        })
    return {k: v for k, v in env.items() if k in keys}
