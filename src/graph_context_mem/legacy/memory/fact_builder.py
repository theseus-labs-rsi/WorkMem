"""Effective state, constraint, responsibility, and decision memories."""
from graph_context_mem.legacy.memory.base import GeneratedMemoryBuilder
from graph_context_mem.legacy.memory.models import MemoryKind


class FactMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.FACT
    prompt_name = 'fact'


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.fact_builder')
del _preserve_public_identity
