"""Context/action/outcome/lesson memories, distinct from procedures."""
from graph_context_mem.legacy.memory.base import GeneratedMemoryBuilder
from graph_context_mem.legacy.memory.models import MemoryKind


class ExperienceMemoryBuilder(GeneratedMemoryBuilder):
    kind = MemoryKind.EXPERIENCE
    prompt_name = 'experience'


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.experience_builder')
del _preserve_public_identity
