"""Immutable contracts for task-conditioned, lane-separated retrieval."""
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from .memory.models import MemoryKind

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

    def __post_init__(self):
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
