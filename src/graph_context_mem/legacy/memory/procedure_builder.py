"""Reusable procedures with preconditions, ordered steps and checks."""
from graph_context_mem.legacy.memory.base import GeneratedMemoryBuilder
from graph_context_mem.legacy.memory.models import MemoryKind


class ProcedureMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.PROCEDURE
    prompt_name = 'procedure'


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.procedure_builder')
del _preserve_public_identity
