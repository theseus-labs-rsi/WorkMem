"""Build compact, provenance-preserving context packages for agent consumption."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from .models import GraphData
from .retrieval import RetrievalResult, SearchRequest


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _raw_node_text(node: Any) -> str:
    return json.dumps(
        node.raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


@dataclass(frozen=True, slots=True)
class ContextPackage:
    payload: dict[str, Any]

    @property
    def truncated(self) -> bool:
        return bool(self.payload.get("truncated"))

    def to_dict(self) -> dict[str, Any]:
        return self.payload

    def to_json(self) -> str:
        return _json(self.payload)


class ContextPackageBuilder:
    def __init__(self, graph: GraphData) -> None:
        self.graph = graph

    @staticmethod
    def _fits(
        payload: dict[str, Any], max_chars: int, reserve: int = 0
    ) -> bool:
        return len(_json(payload)) <= max_chars - reserve

    def _match_entry(self, match: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "item_id": match.item_id,
            "kind": match.kind,
            "node_type": match.node_type,
            "graph_date": match.graph_date,
            "score": round(match.final_score, 8),
            "lexical_rank": match.lexical_rank,
            "semantic_rank": match.semantic_rank,
            "match_offset": match.match_offset,
            "evidence_node_ids": list(match.evidence_node_ids),
        }
        if match.kind == "channel":
            channel = self.graph.channels[match.item_id]
            entry.update(
                {
                    "label": channel.label,
                    "summary": "",
                    "summary_omitted": (
                        "time-aggregated channel summaries are not retrieval-safe"
                    ),
                    "status": channel.status,
                    "relation_origin": channel.relation_origin,
                }
            )
        else:
            entry["snippet"] = match.text[:320]
        return entry

    def _evidence_entry(
        self,
        node_id: str,
        *,
        retrieval_rank: int,
        retrieval_score: float,
        suggested_offset: int,
    ) -> dict[str, Any] | None:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return None
        raw = _raw_node_text(node)
        offset = max(0, min(suggested_offset, max(0, len(raw) - 1)))
        return {
            "node_id": node.node_id,
            "node_type": node.node_type,
            "graph_date": node.graph_date,
            "source_id": node.source_id,
            "root_id": node.root_id,
            "ref_keys": sorted(node.ref.keys()),
            "retrieval_rank": retrieval_rank,
            "retrieval_score": round(retrieval_score, 8),
            "suggested_offset": offset,
            "snippet": raw[offset : offset + 240],
        }

    @staticmethod
    def _chronological_key(entry: dict[str, Any]) -> tuple[Any, ...]:
        graph_date = entry.get("graph_date")
        return (
            not bool(graph_date),
            graph_date or "",
            entry["retrieval_rank"],
            entry["node_id"],
        )

    def _evidence_candidates(
        self, result: RetrievalResult
    ) -> list[tuple[str, int, float, int]]:
        candidates: dict[str, tuple[int, float, int]] = {}
        direct_offsets: dict[str, int] = {}
        for match_rank, match in enumerate(result.matches, start=1):
            for node_id in match.evidence_node_ids:
                direct = match.kind == "g1" and node_id == match.item_id
                score = match.final_score * (1.0 if direct else 0.8)
                offset = match.match_offset if direct else 0
                if direct:
                    direct_offsets.setdefault(node_id, offset)
                current = candidates.get(node_id)
                if current is None or score > current[1]:
                    candidates[node_id] = (match_rank, score, offset)
        for path in result.expansion_paths:
            current = candidates.get(path.to_node_id)
            rank = len(result.matches) + path.hop
            if current is None or path.score > current[1]:
                candidates[path.to_node_id] = (rank, path.score, 0)
        return [
            (node_id, rank, score, direct_offsets.get(node_id, offset))
            for node_id, (rank, score, offset) in sorted(
                candidates.items(),
                key=lambda item: (-item[1][1], item[1][0], item[0]),
            )
        ]

    def build(
        self,
        result: RetrievalResult,
        request: SearchRequest,
        *,
        max_chars: int = 6_000,
    ) -> ContextPackage:
        if max_chars < 256:
            raise ValueError("max_chars must be at least 256")
        payload: dict[str, Any] = {
            "query": result.query,
            "run_id": self.graph.run_id,
            "filters": {
                "start_date": request.start_date,
                "end_date": request.end_date,
                "node_types": (
                    sorted(request.node_types) if request.node_types else None
                ),
                "expand_hops": request.expand_hops,
                "max_neighbors": request.max_neighbors,
                "relation_types": (
                    sorted(request.relation_types)
                    if request.relation_types
                    else None
                ),
            },
            "matches": [],
            "evidence": [],
            "evidence_order": "graph_date_ascending_after_relevance_selection",
            "expansion_paths": [],
            "uncertainties": [],
            "truncated": False,
            "continuation": {
                "omitted_match_count": 0,
                "omitted_evidence_count": 0,
                "omitted_path_count": 0,
                "read_evidence": [],
            },
        }
        if not self._fits(payload, max_chars):
            raise ValueError("max_chars budget cannot contain the required package envelope")
        reserve = min(160, max_chars // 10)

        candidates = self._evidence_candidates(result)
        omitted_evidence: list[tuple[str, int]] = []
        for node_id, rank, score, offset in candidates:
            entry = self._evidence_entry(
                node_id,
                retrieval_rank=rank,
                retrieval_score=score,
                suggested_offset=offset,
            )
            if entry is None:
                continue
            payload["evidence"].append(entry)
            # Keep room for drill-down offsets and the paths explaining evidence.
            if not self._fits(payload, max_chars, min(4000, max_chars // 3)):
                payload["evidence"].pop()
                omitted_evidence.append((node_id, offset))
        payload["evidence"].sort(key=self._chronological_key)

        omitted_paths = 0
        def add_path(path: Any) -> None:
            nonlocal omitted_paths
            entry = {
                "seed_node_id": path.seed_node_id,
                "from_node_id": path.from_node_id,
                "edge_id": path.edge_id,
                "relation_type": path.relation_type,
                "to_node_id": path.to_node_id,
                "hop": path.hop,
                "score": round(path.score, 8),
            }
            payload["expansion_paths"].append(entry)
            if not self._fits(
                payload, max_chars, reserve
            ):
                payload["expansion_paths"].pop()
                omitted_paths += 1

        # Retain at least the strongest explanation before verbose match metadata.
        if result.expansion_paths:
            add_path(result.expansion_paths[0])
        omitted_matches = 0
        for match in result.matches:
            payload["matches"].append(self._match_entry(match))
            if not self._fits(payload, max_chars, reserve):
                payload["matches"].pop()
                omitted_matches += 1
        for path in result.expansion_paths[1:]:
            add_path(path)

        for match in result.matches:
            if match.kind != "channel":
                continue
            channel = self.graph.channels[match.item_id]
            if channel.status and channel.status not in {"active", "confirmed"}:
                uncertainty = {
                    "item_id": channel.node_id,
                    "status": channel.status,
                    "reason": (
                        "Channel is an inferred retrieval structure and must be "
                        "verified against G1 evidence."
                    ),
                }
                payload["uncertainties"].append(uncertainty)
                if not self._fits(
                    payload, max_chars, min(600, max_chars // 10)
                ):
                    payload["uncertainties"].pop()

        continuation = payload["continuation"]
        continuation["omitted_match_count"] = omitted_matches
        continuation["omitted_evidence_count"] = len(omitted_evidence)
        continuation["omitted_path_count"] = omitted_paths
        payload["truncated"] = bool(
            omitted_matches or omitted_evidence or omitted_paths
        )

        for node_id, offset in omitted_evidence[:20]:
            continuation["read_evidence"].append(
                {"node_id": node_id, "offset": offset}
            )
            if not self._fits(payload, max_chars):
                continuation["read_evidence"].pop()
                break

        while not self._fits(payload, max_chars):
            payload["truncated"] = True
            if continuation["read_evidence"]:
                continuation["read_evidence"].pop()
            elif payload["expansion_paths"]:
                payload["expansion_paths"].pop()
                continuation["omitted_path_count"] += 1
            elif payload["matches"]:
                payload["matches"].pop()
                continuation["omitted_match_count"] += 1
            elif payload["evidence"]:
                removed = min(
                    payload["evidence"],
                    key=lambda entry: (
                        entry["retrieval_score"],
                        -entry["retrieval_rank"],
                        entry["node_id"],
                    ),
                )
                payload["evidence"].remove(removed)
                continuation["omitted_evidence_count"] += 1
                continuation["read_evidence"] = [
                    {
                        "node_id": removed["node_id"],
                        "offset": removed["suggested_offset"],
                    }
                ]
            else:
                payload["continuation"] = {
                    "omitted_match_count": len(result.matches),
                    "omitted_evidence_count": len(candidates),
                    "omitted_path_count": len(result.expansion_paths),
                    "read_evidence": [],
                }
                break

        return ContextPackage(payload)
