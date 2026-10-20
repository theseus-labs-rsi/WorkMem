"""Public typed Memory contracts; candidates are proposals, not canonical state."""
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from graph_context_mem.legacy.derived_models import Granularity


class FrozenAttributes(dict):
    """JSON-compatible immutable mapping; nested values are frozen too."""
    def _immutable(self, *args, **kwargs):
        raise TypeError('Canonical Memory attributes are immutable')
    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _immutable

    def __deepcopy__(self, memo):
        return self


def freeze_attributes(value):
    if isinstance(value, dict):
        return FrozenAttributes((key,freeze_attributes(item)) for key,item in value.items())
    if isinstance(value, (list,tuple)):
        return tuple(freeze_attributes(item) for item in value)
    if value is None or isinstance(value,(str,int,float,bool)):
        return value
    raise TypeError('Canonical attributes must contain JSON values')


class MemoryKind(StrEnum):
    FACT = 'fact'
    PROCEDURE = 'procedure'
    PREFERENCE = 'preference'
    EXPERIENCE = 'experience'


@dataclass(frozen=True, slots=True)
class MemoryScope:
    task_types: tuple[str, ...] = ()
    project_ids: tuple[str, ...] = ()
    stages: tuple[str, ...] = ()
    deliverable_types: tuple[str, ...] = ()
    audiences: tuple[str, ...] = ()
    entity_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    candidate_id: str
    kind: MemoryKind
    statement: str
    scope: MemoryScope
    source_granularity: Granularity
    source_window_ids: tuple[str, ...]
    evidence_node_ids: tuple[str, ...]
    decision_thread_ids: tuple[str, ...]
    explicit: bool
    outcome_verified: bool
    confidence: float
    valid_from: str
    valid_to: str | None
    available_from: str
    promotion_state: str
    attributes: dict[str, Any]
    builder_version: str


@dataclass(frozen=True, slots=True)
class CanonicalMemory:
    memory_id: str
    kind: MemoryKind
    statement: str
    scope: MemoryScope
    lifecycle: str
    valid_from: str
    valid_to: str | None
    available_from: str
    support_candidate_ids: tuple[str, ...]
    contradiction_candidate_ids: tuple[str, ...]
    evidence_node_ids: tuple[str, ...]
    version: int
    supersedes_memory_id: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    source_window_ids: tuple[str, ...] = ()
    explicit: bool = False
    outcome_verified: bool = False

    def __post_init__(self):
        object.__setattr__(self,'attributes',freeze_attributes(self.attributes))


@dataclass(frozen=True, slots=True)
class ReconcileDecision:
    action: str
    memory_id: str | None
    statement: str
    scope: MemoryScope
    reason: str


@dataclass(frozen=True, slots=True)
class ReconcileState:
    versions: tuple[CanonicalMemory, ...]
    current: tuple[CanonicalMemory, ...]
    decisions: tuple[ReconcileDecision, ...]
    candidates: tuple[MemoryCandidate, ...] = ()


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.models')
del _preserve_public_identity
