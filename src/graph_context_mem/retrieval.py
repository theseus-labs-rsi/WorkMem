"""Hybrid rank fusion and bounded evidence expansion over explicit G1 edges."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from typing import Iterable, Sequence

from .index import GraphIndex, SearchHit
from .models import GraphData, GraphEdge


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


_RELATION_WEIGHTS = {
    "im_doc_share": 1.0,
    "im_reply": 1.0,
    "meeting_chat": 1.0,
    "meeting_doc_share": 1.0,
    "comment_doc": 0.9,
    "edit_doc": 0.9,
    "attend_meeting": 0.8,
    "send_im": 0.8,
    "doc_sequence": 0.4,
    "meeting_sequence": 0.4,
    "im_sequence": 0.3,
}


def _date_allowed(value: str | None, start_date: str | None, end_date: str | None) -> bool:
    if value is None:
        return start_date is None and end_date is None
    if start_date and value < start_date:
        return False
    if end_date and value > end_date:
        return False
    return True


class HybridRetriever:
    def __init__(self, index: GraphIndex, graph: GraphData, *, rrf_k: int = 60) -> None:
        if index.run_id != graph.run_id:
            raise ValueError("Index and graph run identifiers do not match")
        self.index = index
        self.graph = graph
        self.rrf_k = rrf_k
        self._adjacency: dict[str, list[tuple[str, GraphEdge]]] = defaultdict(list)
        for edge in graph.edges.values():
            self._adjacency[edge.from_node_id].append((edge.to_node_id, edge))
            self._adjacency[edge.to_node_id].append((edge.from_node_id, edge))
        for neighbors in self._adjacency.values():
            neighbors.sort(key=lambda value: (value[1].relation_type, value[1].edge_id, value[0]))

    def _channel_members(self, channel_id: str, request: SearchRequest) -> tuple[str, ...]:
        channel = self.graph.channels[channel_id]
        selected = []
        for node_id in channel.member_node_ids:
            node = self.graph.nodes.get(node_id)
            if node is None:
                continue
            if request.node_types and node.node_type not in request.node_types:
                continue
            if not _date_allowed(node.graph_date, request.start_date, request.end_date):
                continue
            selected.append(node_id)
        return tuple(selected)

    def _hit_allowed(self, hit: SearchHit, request: SearchRequest) -> bool:
        if hit.kind == "channel":
            return bool(self._channel_members(hit.item_id, request))
        if request.node_types and hit.node_type not in request.node_types:
            return False
        return _date_allowed(hit.graph_date, request.start_date, request.end_date)

    def _fuse(self, lexical: Sequence[SearchHit], semantic: Sequence[SearchHit], request: SearchRequest):
        values: dict[str, dict[str, object]] = {}
        for name, hits in (("lexical", lexical), ("semantic", semantic)):
            for rank, hit in enumerate(hits, start=1):
                if not self._hit_allowed(hit, request):
                    continue
                entry = values.setdefault(hit.item_id, {"hit": hit, "score": 0.0})
                entry[f"{name}_rank"] = rank
                entry[f"{name}_score"] = getattr(hit, f"{name}_score")
                entry["score"] = float(entry["score"]) + 1.0 / (self.rrf_k + rank)
        matches: list[RetrievalMatch] = []
        for item_id, entry in values.items():
            hit = entry["hit"]
            assert isinstance(hit, SearchHit)
            score = float(entry["score"]) + (0.001 if hit.kind == "channel" else 0.0)
            evidence = self._channel_members(item_id, request) if hit.kind == "channel" else (item_id,)
            matches.append(
                RetrievalMatch(
                    item_id=item_id,
                    kind=hit.kind,
                    node_type=hit.node_type,
                    graph_date=hit.graph_date,
                    text=hit.text,
                    final_score=score,
                    lexical_rank=entry.get("lexical_rank"),
                    semantic_rank=entry.get("semantic_rank"),
                    lexical_score=float(entry.get("lexical_score", 0.0)),
                    semantic_score=float(entry.get("semantic_score", 0.0)),
                    evidence_node_ids=evidence,
                )
            )
        return sorted(matches, key=lambda match: (-match.final_score, match.item_id))[: request.top_k]

    def expand_nodes(
        self,
        seed_node_ids: Iterable[str],
        *,
        hops: int,
        max_neighbors: int,
        relation_types: set[str] | frozenset[str] | None = None,
        seed_score: float,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: set[str] | frozenset[str] | None = None,
    ) -> tuple[ExpansionPath, ...]:
        if hops <= 0 or max_neighbors <= 0:
            return ()
        if hops > 2:
            raise ValueError("hops must not exceed 2")
        paths: list[ExpansionPath] = []
        seen_nodes = set(seed_node_ids)
        seen_steps: set[tuple[str, str, str]] = set()
        queue = deque((seed_id, seed_id, 0) for seed_id in sorted(seen_nodes))
        while queue and len(paths) < max_neighbors:
            seed_id, current_id, current_hop = queue.popleft()
            if current_hop >= hops:
                continue
            candidates: list[tuple[float, str, GraphEdge]] = []
            for neighbor_id, edge in self._adjacency.get(current_id, ()):
                if relation_types and edge.relation_type not in relation_types:
                    continue
                node = self.graph.nodes.get(neighbor_id)
                if node is None:
                    continue
                if node_types and node.node_type not in node_types:
                    continue
                if not _date_allowed(node.graph_date, start_date, end_date):
                    continue
                hop = current_hop + 1
                relation_weight = _RELATION_WEIGHTS.get(edge.relation_type, 0.7)
                score = seed_score * (0.6**hop) * relation_weight
                candidates.append((score, neighbor_id, edge))
            candidates.sort(key=lambda value: (-value[0], value[2].edge_id, value[1]))
            for score, neighbor_id, edge in candidates:
                step = (current_id, edge.edge_id, neighbor_id)
                if step in seen_steps or neighbor_id in seen_nodes:
                    continue
                seen_steps.add(step)
                seen_nodes.add(neighbor_id)
                hop = current_hop + 1
                paths.append(
                    ExpansionPath(
                        seed_node_id=seed_id,
                        from_node_id=current_id,
                        edge_id=edge.edge_id,
                        relation_type=edge.relation_type,
                        to_node_id=neighbor_id,
                        hop=hop,
                        score=score,
                    )
                )
                if hop < hops:
                    queue.append((seed_id, neighbor_id, hop))
                if len(paths) >= max_neighbors:
                    break
        return tuple(paths)

    def search(self, request: SearchRequest, query_vector: Sequence[float]) -> RetrievalResult:
        candidates = self.index.search(
            request.query,
            query_vector,
            top_k=max(20, request.top_k * 4),
        )
        matches = self._fuse(candidates.lexical, candidates.semantic, request)
        expanded_matches: list[RetrievalMatch] = []
        all_paths: list[ExpansionPath] = []
        seen_paths: set[tuple[str, str, str]] = set()
        for match in matches:
            paths = self.expand_nodes(
                match.evidence_node_ids,
                hops=request.expand_hops,
                max_neighbors=request.max_neighbors,
                relation_types=request.relation_types,
                seed_score=match.final_score,
                start_date=request.start_date,
                end_date=request.end_date,
                node_types=request.node_types,
            )
            evidence = list(match.evidence_node_ids)
            for path in paths:
                key = (path.from_node_id, path.edge_id, path.to_node_id)
                if key not in seen_paths:
                    seen_paths.add(key)
                    all_paths.append(path)
                if path.to_node_id not in evidence:
                    evidence.append(path.to_node_id)
            expanded_matches.append(replace(match, evidence_node_ids=tuple(evidence)))
        all_paths.sort(key=lambda path: (-path.score, path.edge_id, path.to_node_id))
        return RetrievalResult(
            query=request.query,
            matches=tuple(expanded_matches),
            expansion_paths=tuple(all_paths[: request.top_k * request.max_neighbors]),
        )
