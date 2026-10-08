"""Cutoff-aware hybrid retrieval and globally budgeted graph expansion."""

from __future__ import annotations

from collections import defaultdict
import heapq
from typing import Iterable, Mapping, Sequence

from .index import GraphIndex, SearchHit
from .models import GraphData, GraphEdge
from .retrieval_types import (
    ExpansionPath,
    RetrievalMatch,
    RetrievalResult,
    SearchRequest,
)


RELATION_WEIGHTS = {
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


def date_allowed(
    value: str | None, start_date: str | None, end_date: str | None
) -> bool:
    if value is None or not value.strip():
        return start_date is None and end_date is None
    return not ((start_date and value < start_date) or (end_date and value > end_date))


class HybridRetriever:
    def __init__(
        self, index: GraphIndex, graph: GraphData, *, rrf_k: int = 60
    ) -> None:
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
            neighbors.sort(key=lambda item: (item[1].edge_id, item[0]))
        self._member_channels: dict[str, list[str]] = defaultdict(list)
        for channel in graph.channels.values():
            for node_id in channel.member_node_ids:
                self._member_channels[node_id].append(channel.node_id)

    def _channel_members(
        self, channel_id: str, request: SearchRequest
    ) -> tuple[str, ...]:
        channel = self.graph.channels[channel_id]
        return tuple(
            node_id
            for node_id in channel.member_node_ids
            if (node := self.graph.nodes.get(node_id)) is not None
            and (not request.node_types or node.node_type in request.node_types)
            and date_allowed(node.graph_date, request.start_date, request.end_date)
        )

    def _hit_allowed(self, hit: SearchHit, request: SearchRequest) -> bool:
        if hit.kind == "channel":
            return bool(self._channel_members(hit.item_id, request))
        return (
            (not request.node_types or hit.node_type in request.node_types)
            and date_allowed(hit.graph_date, request.start_date, request.end_date)
        )

    def _channel_hit(self, channel_id: str) -> SearchHit:
        channel = self.graph.channels[channel_id]
        return SearchHit(
            item_id=channel_id,
            kind="channel",
            node_type="channel",
            graph_date=None,
            text="\n".join(filter(None, (channel.node_id, channel.label))),
        )

    def _fuse(
        self,
        lexical: Sequence[SearchHit],
        semantic: Sequence[SearchHit],
        request: SearchRequest,
    ) -> list[RetrievalMatch]:
        values: dict[str, dict[str, object]] = {}
        for name, hits in (("lexical", lexical), ("semantic", semantic)):
            for rank, hit in enumerate(hits, start=1):
                if not self._hit_allowed(hit, request):
                    continue
                contribution = 1.0 / (self.rrf_k + rank)
                entry = values.setdefault(hit.item_id, {"hit": hit, "score": 0.0})
                entry[f"{name}_rank"] = rank
                entry[f"{name}_score"] = getattr(hit, f"{name}_score")
                entry["score"] = float(entry["score"]) + contribution
                if hit.kind == "g1":
                    for channel_id in self._member_channels.get(hit.item_id, ()):
                        if not self._channel_members(channel_id, request):
                            continue
                        channel_entry = values.setdefault(
                            channel_id,
                            {"hit": self._channel_hit(channel_id), "score": 0.0},
                        )
                        old_rank = channel_entry.get(f"{name}_rank")
                        if old_rank is None or rank < int(old_rank):
                            channel_entry[f"{name}_rank"] = rank
                            channel_entry[f"{name}_score"] = getattr(
                                hit, f"{name}_score"
                            )
                        channel_entry["score"] = (
                            float(channel_entry["score"]) + contribution * 0.5
                        )

        matches: list[RetrievalMatch] = []
        for item_id, entry in values.items():
            hit = entry["hit"]
            assert isinstance(hit, SearchHit)
            evidence = (
                self._channel_members(item_id, request)
                if hit.kind == "channel"
                else (item_id,)
            )
            matches.append(
                RetrievalMatch(
                    item_id=item_id,
                    kind=hit.kind,
                    node_type=hit.node_type,
                    graph_date=hit.graph_date,
                    text=hit.text,
                    match_offset=hit.match_offset,
                    final_score=float(entry["score"]),
                    lexical_rank=entry.get("lexical_rank"),
                    semantic_rank=entry.get("semantic_rank"),
                    lexical_score=float(entry.get("lexical_score", 0.0)),
                    semantic_score=float(entry.get("semantic_score", 0.0)),
                    evidence_node_ids=evidence,
                )
            )
        return sorted(matches, key=lambda item: (-item.final_score, item.item_id))[
            : request.top_k
        ]

    def expand_nodes(
        self,
        seed_node_ids: Iterable[str],
        *,
        hops: int,
        max_neighbors: int,
        relation_types: set[str] | frozenset[str] | None = None,
        seed_score: float = 1.0,
        seed_scores: Mapping[str, float] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: set[str] | frozenset[str] | None = None,
    ) -> tuple[ExpansionPath, ...]:
        if hops <= 0 or max_neighbors <= 0:
            return ()
        if hops > 2:
            raise ValueError("hops must not exceed 2")
        initial = {
            node_id: float(seed_scores.get(node_id, seed_score))
            if seed_scores
            else seed_score
            for node_id in set(seed_node_ids)
        }
        queue = [
            (-score, node_id, node_id, 0, (node_id,))
            for node_id, score in initial.items()
        ]
        heapq.heapify(queue)
        best_node_score = dict(initial)
        paths: list[ExpansionPath] = []
        while queue and len(paths) < max_neighbors:
            negative_score, seed_id, current_id, current_hop, visited = heapq.heappop(
                queue
            )
            if current_hop >= hops:
                continue
            for neighbor_id, edge in self._adjacency.get(current_id, ()):
                if neighbor_id in visited:
                    continue
                if relation_types and edge.relation_type not in relation_types:
                    continue
                if edge.graph_date and not date_allowed(
                    edge.graph_date, start_date, end_date
                ):
                    continue
                node = self.graph.nodes.get(neighbor_id)
                if node is None or (
                    node_types and node.node_type not in node_types
                ):
                    continue
                if not date_allowed(node.graph_date, start_date, end_date):
                    continue
                score = (
                    -negative_score
                    * 0.6
                    * RELATION_WEIGHTS.get(edge.relation_type, 0.7)
                )
                if score <= best_node_score.get(neighbor_id, -1.0):
                    continue
                best_node_score[neighbor_id] = score
                hop = current_hop + 1
                paths.append(
                    ExpansionPath(
                        seed_id,
                        current_id,
                        edge.edge_id,
                        edge.relation_type,
                        neighbor_id,
                        hop,
                        score,
                    )
                )
                if hop < hops:
                    heapq.heappush(
                        queue,
                        (-score, seed_id, neighbor_id, hop, (*visited, neighbor_id)),
                    )
                if len(paths) >= max_neighbors:
                    break
        return tuple(
            sorted(paths, key=lambda item: (-item.score, item.edge_id, item.to_node_id))
        )

    def search(
        self, request: SearchRequest, query_vector: Sequence[float]
    ) -> RetrievalResult:
        allowed_item_ids = {
            node.node_id for node in self.graph.nodes.values()
            if (not request.node_types or node.node_type in request.node_types)
            and date_allowed(node.graph_date, request.start_date, request.end_date)
        }
        allowed_item_ids.update(
            channel_id for channel_id in self.graph.channels
            if self._channel_members(channel_id, request)
        )
        candidates = self.index.search(
            request.query, query_vector, top_k=max(20, request.top_k * 4),
            allowed_item_ids=allowed_item_ids,
        )
        matches = self._fuse(candidates.lexical, candidates.semantic, request)
        seed_scores: dict[str, float] = {}
        for match in matches:
            for node_id in match.evidence_node_ids:
                seed_scores[node_id] = max(
                    seed_scores.get(node_id, 0.0), match.final_score
                )
        paths = self.expand_nodes(
            seed_scores,
            hops=request.expand_hops,
            max_neighbors=request.max_neighbors,
            relation_types=request.relation_types,
            seed_scores=seed_scores,
            start_date=request.start_date,
            end_date=request.end_date,
            node_types=request.node_types,
        )
        expanded: list[RetrievalMatch] = []
        for match in matches:
            evidence = list(match.evidence_node_ids)
            seeds = set(evidence)
            for path in paths:
                if path.seed_node_id in seeds and path.to_node_id not in evidence:
                    evidence.append(path.to_node_id)
            expanded.append(
                RetrievalMatch(
                    match.item_id,
                    match.kind,
                    match.node_type,
                    match.graph_date,
                    match.text,
                    match.match_offset,
                    match.final_score,
                    match.lexical_rank,
                    match.semantic_rank,
                    match.lexical_score,
                    match.semantic_score,
                    tuple(evidence),
                )
            )
        return RetrievalResult(request.query, tuple(expanded), paths)
