"""Reusable procedures with preconditions, ordered steps and checks."""
from .base import GeneratedMemoryBuilder
from .models import MemoryKind


class ProcedureMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.PROCEDURE
    prompt_name = 'procedure'
