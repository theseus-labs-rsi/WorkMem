"""Scoped explicit preferences and conservatively promoted inferences."""
from .base import GeneratedMemoryBuilder
from .models import MemoryKind


class PreferenceMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.PREFERENCE
    prompt_name = 'preference'
