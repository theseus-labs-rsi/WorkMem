"""Typed workspace Memory construction API."""
from graph_context_mem.legacy.memory.models import MemoryCandidate, MemoryKind, MemoryScope
from graph_context_mem.legacy.memory.base import MemoryBuilder, MemoryBuilderInput, GeneratedMemoryBuilder
from graph_context_mem.legacy.memory.fact_builder import FactMemoryBuilder
from graph_context_mem.legacy.memory.procedure_builder import ProcedureMemoryBuilder
from graph_context_mem.legacy.memory.preference_builder import PreferenceMemoryBuilder
from graph_context_mem.legacy.memory.experience_builder import ExperienceMemoryBuilder

__all__ = ['MemoryCandidate', 'MemoryKind', 'MemoryScope', 'MemoryBuilder',
    'MemoryBuilderInput', 'GeneratedMemoryBuilder', 'FactMemoryBuilder',
    'ProcedureMemoryBuilder', 'PreferenceMemoryBuilder', 'ExperienceMemoryBuilder']


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory')
del _preserve_public_identity
