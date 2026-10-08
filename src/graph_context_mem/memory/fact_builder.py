"""Effective state, constraint, responsibility, and decision memories."""
from .base import GeneratedMemoryBuilder
from .models import MemoryKind


class FactMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.FACT
    prompt_name = 'fact'
