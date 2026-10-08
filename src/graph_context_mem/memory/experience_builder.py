"""Context/action/outcome/lesson memories, distinct from procedures."""
from .base import GeneratedMemoryBuilder
from .models import MemoryKind


class ExperienceMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.EXPERIENCE
    prompt_name = 'experience'
