"""Immutable contracts for task-conditioned, lane-separated retrieval."""
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from collections.abc import Mapping
from types import MappingProxyType
from pydantic import BaseModel, ConfigDict
from graph_context_mem.legacy.memory.models import MemoryKind


class TaskContext(BaseModel):
    """MCP input schema for explicit task requirements, never retrieval hints."""
    model_config = ConfigDict(extra='forbid', strict=True)
    entities: list[str] = []
    project_ids: list[str] = []
    task_types: list[str] = []
    stage: str | None = None
    deliverable_type: str | None = None
    audience: str | None = None


def freeze_task_context(context):
    if context is None:
        return None
    if isinstance(context, TaskContext):
        context = context.model_dump(exclude_unset=True)
    if not isinstance(context, Mapping) or set(context)-set(TaskContext.model_fields):
        raise ValueError('task_context must contain only the six task dimensions')
    result = {}
    for key, value in context.items():
        if key in ('entities', 'project_ids', 'task_types'):
            if not isinstance(value, (list, tuple)) or any(not isinstance(v, str) or not v.strip() for v in value):
                raise ValueError('task_context list dimensions require nonempty strings')
            result[key] = tuple(value)
        else:
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError('task_context scalar dimensions require a nonempty string or null')
            result[key] = value
    return MappingProxyType(result)

@dataclass(frozen=True, slots=True)
class TaskProfile:
    intent: str = 'retrieve'
    entities: tuple[str,...] = ()
    project_ids: tuple[str,...] = ()
    start_date: str | None = None
    end_date: str | None = None
    task_types: tuple[str,...] = ()
    stage: str | None = None
    deliverable_type: str | None = None
    audience: str | None = None
    requested_memory_kinds: tuple[MemoryKind,...] = tuple(MemoryKind)

@dataclass(frozen=True, slots=True)
class LaneBudget:
    lane: str
    top_k: int
    max_chars: int

@dataclass(frozen=True, slots=True)
class SearchPlan:
    profile: TaskProfile
    lane_budgets: tuple[LaneBudget,...]
    direct_fine_search: bool

@dataclass(frozen=True, slots=True)
class UnifiedSearchRequest:
    query: str
    reference_time: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    memory_kinds: tuple[MemoryKind,...] = ()
    top_k: int = 12
    max_chars: int = 8000
    task_context: Mapping[str,Any] | None = None

    def __post_init__(self):
        object.__setattr__(self, 'task_context', freeze_task_context(self.task_context))
        if not self.query.strip() or self.top_k < 1 or self.max_chars < 2:
            raise ValueError('Nonempty query, positive top_k and max_chars >= 2 required')
        for value in (self.reference_time,self.start_date,self.end_date):
            if value is not None: date.fromisoformat(value)
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError('Inverted date range')
        for kind in self.memory_kinds: MemoryKind(kind)

@dataclass(frozen=True, slots=True)
class UnifiedMatch:
    item_id: str
    version_id: str
    lane: str
    score: float
    item: dict[str,Any]
    evidence_node_ids: tuple[str,...]
    lexical_rank: int | None = None
    semantic_rank: int | None = None
    scope_uncertain: bool = False

@dataclass(frozen=True, slots=True)
class UnifiedRetrievalResult:
    profile: TaskProfile
    search_plan: SearchPlan
    lane_matches: dict[str,tuple[UnifiedMatch,...]]
    coverage: dict[str,Any]
    evidence_handles: tuple[dict[str,Any],...]
    context_package: Any
    raw_result: Any = None

    @property
    def memory_matches(self):
        return tuple(match for lane,matches in self.lane_matches.items()
                     if lane.startswith('memory:') for match in matches)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.query_models')
del _preserve_public_identity
