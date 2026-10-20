"""Request and result types for GraphContextMem retrieval."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str
    top_k: int = 8
    start_date: str | None = None
    end_date: str | None = None
    node_types: frozenset[str] | None = None
    expand_hops: int = 1
    max_neighbors: int = 8
    relation_types: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not self.query.strip():
            raise ValueError("query must not be empty")
        if self.top_k < 1:
            raise ValueError("top_k must be positive")
        if self.expand_hops < 0 or self.expand_hops > 2:
            raise ValueError("expand_hops must be between 0 and 2")
        if self.max_neighbors < 0:
            raise ValueError("max_neighbors must not be negative")


@dataclass(frozen=True, slots=True)
class RetrievalMatch:
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    text: str
    match_offset: int
    final_score: float
    lexical_rank: int | None
    semantic_rank: int | None
    lexical_score: float
    semantic_score: float
    evidence_node_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExpansionPath:
    seed_node_id: str
    from_node_id: str
    edge_id: str
    relation_type: str
    to_node_id: str
    hop: int
    score: float


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    query: str
    matches: tuple[RetrievalMatch, ...]
    expansion_paths: tuple[ExpansionPath, ...]


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.retrieval_types')
del _preserve_public_identity
