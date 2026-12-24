"""Resolve deployment settings only when the corresponding feature is used."""
import os
from pathlib import Path


def required(name, env=None):
    value = (os.environ if env is None else env).get(name, '').strip()
    if not value:
        raise ValueError(f'{name} is required')
    return value


def resolve_agent_path(path=None, env=None, *, daily=False):
    env = os.environ if env is None else env
    if not path and daily:
        path = env.get('GRAPH_CONTEXT_DAILY_AGENT_PATH', '').strip()
    return Path(path or required('GRAPH_CONTEXT_AGENT_PATH', env)).expanduser().resolve()
