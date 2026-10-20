"""Best-first graph expansion for hybrid retrieval."""

from __future__ import annotations

import heapq

from graph_context_mem.legacy.retrieval_engine import HybridRetriever as Base, RELATION_WEIGHTS, date_allowed
from graph_context_mem.retrieval.types import ExpansionPath


class HybridRetriever(Base):
    def expand_nodes(
        self, seed_node_ids, *, hops, max_neighbors, relation_types=None,
        seed_score=1.0, seed_scores=None, start_date=None, end_date=None,
        node_types=None,
    ):
        if hops <= 0 or max_neighbors <= 0:
            return ()
        if hops > 2:
            raise ValueError("hops must not exceed 2")
        initial = {
            node_id: float(seed_scores.get(node_id, seed_score))
            if seed_scores else seed_score
            for node_id in set(seed_node_ids)
        }
        accepted = dict(initial)
        queue = []

        def enqueue(seed_id, current_id, score, hop, visited):
            if hop >= hops:
                return
            for neighbor_id, edge in self._adjacency.get(current_id, ()):
                node = self.graph.nodes.get(neighbor_id)
                blocked = (
                    neighbor_id in visited
                    or (relation_types and edge.relation_type not in relation_types)
                    or (edge.graph_date and not date_allowed(
                        edge.graph_date, start_date, end_date
                    ))
                    or node is None
                    or (node_types and node.node_type not in node_types)
                    or not date_allowed(node.graph_date, start_date, end_date)
                )
                if blocked:
                    continue
                next_score = score * 0.6 * RELATION_WEIGHTS.get(
                    edge.relation_type, 0.7
                )
                heapq.heappush(queue, (
                    -next_score, seed_id, current_id, edge.edge_id,
                    neighbor_id, hop + 1, visited,
                ))

        for node_id, score in initial.items():
            enqueue(node_id, node_id, score, 0, (node_id,))

        paths = []
        while queue and len(paths) < max_neighbors:
            neg_score, seed_id, source_id, edge_id, target_id, hop, visited = (
                heapq.heappop(queue)
            )
            score = -neg_score
            if score <= accepted.get(target_id, -1.0):
                continue
            accepted[target_id] = score
            edge = self.graph.edges[edge_id]
            paths.append(ExpansionPath(
                seed_id, source_id, edge_id, edge.relation_type,
                target_id, hop, score,
            ))
            enqueue(seed_id, target_id, score, hop, (*visited, target_id))
        return tuple(paths)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.best_first')
del _preserve_public_identity
