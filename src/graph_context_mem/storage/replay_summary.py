"""Validate summary mappings and compile read-only views without changing sources."""


def render_replay_summary(value, *, allow_legacy=False, allow_empty=False, field='summary'):
    """New generators require mappings; historical readers may opt into strings."""
    if allow_legacy and isinstance(value, str):
        if not allow_empty and not value.strip():
            raise ValueError(f'{field} must be nonempty')
        return value
    if not isinstance(value, dict) or (not value and not allow_empty):
        raise ValueError(f'{field} must be a {"possibly empty" if allow_empty else "nonempty"} key-value object')
    for key, detail in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f'{field} keys must be nonempty strings')
        if not isinstance(detail, str) or not detail.strip():
            raise ValueError(f'{field}[{key!r}] must contain nonempty detailed text')
    return '\n\n'.join(f'## {key}\n\n{detail}' for key, detail in value.items())


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_summary')
del _preserve_public_identity
