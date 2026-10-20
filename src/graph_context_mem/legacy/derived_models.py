"""Immutable public contracts for versioned derived graph artifacts."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Granularity(StrEnum):
    FINE = "fine"
    BASE = "base"
    MONTH = "month"
    QUARTER = "quarter"


@dataclass(frozen=True, slots=True)
class WindowSpec:
    window_id: str
    granularity: Granularity
    start_date: str
    end_date: str
    available_from: str
    node_ids: tuple[str, ...]
    parent_ids: tuple[str, ...] = ()
    previous_id: str | None = None


@dataclass(frozen=True, slots=True)
class WindowRelation:
    relation_id: str
    relation_type: str
    from_id: str
    to_id: str
    producer: str
    evidence_node_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReplayEntry:
    entry_id: str
    window_id: str
    granularity: Granularity
    start_date: str
    end_date: str
    available_from: str
    title: str
    narrative: str
    project_ids: tuple[str, ...]
    state_changes: tuple[str, ...]
    unresolved_questions: tuple[str, ...]
    decision_thread_ids: tuple[str, ...]
    evidence_node_ids: tuple[str, ...]
    version: int


@dataclass(frozen=True, slots=True)
class ProjectEvolution:
    project_id: str
    name: str
    aliases: tuple[str, ...]
    goal: str
    current_state: str
    actor_ids: tuple[str, ...]
    task_ids: tuple[str, ...]
    window_ids: tuple[str, ...]
    decision_thread_ids: tuple[str, ...]
    evidence_node_ids: tuple[str, ...]
    valid_from: str
    valid_to: str | None
    available_from: str
    version: int


@dataclass(frozen=True, slots=True)
class DecisionThread:
    decision_id: str
    project_id: str
    question: str
    options: tuple[str, ...]
    discussion: str
    decision: str | None
    execution: str | None
    outcome: str | None
    status: str
    window_ids: tuple[str, ...]
    evidence_node_ids: tuple[str, ...]
    valid_from: str
    valid_to: str | None
    available_from: str
    version: int


@dataclass(frozen=True, slots=True)
class BuildManifest:
    schema_version: int
    build_id: str
    run_id: str
    graph_fingerprint: str
    start_date: str
    end_date: str
    status: str
    files: dict[str, str] = field(default_factory=dict)
    parent_build_id: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    # Caller-supplied generator/model/prompt/config metadata must exclude secrets.
    provenance: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def complete(cls, **values: Any) -> BuildManifest:
        return cls(schema_version=1, status="complete", **values)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.derived_models')
del _preserve_public_identity
