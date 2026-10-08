"""Public typed Memory contracts; candidates are proposals, not canonical state."""
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from ..derived_models import Granularity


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
