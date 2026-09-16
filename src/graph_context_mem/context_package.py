"""Build compact, provenance-preserving context packages for agent consumption."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from .index import node_search_text
from .models import GraphData
from .retrieval import RetrievalResult, SearchRequest


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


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
    def _fits(payload: dict[str, Any], max_chars: int, reserve: int = 0) -> bool:
        return len(_json(payload)) <= max_chars - reserve

    def _match_entry(self, match) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "item_id": match.item_id,
            "kind": match.kind,
            "node_type": match.node_type,
            "graph_date": match.graph_date,
            "score": round(match.final_score, 8),
            "lexical_rank": match.lexical_rank,
            "semantic_rank": match.semantic_rank,
            "evidence_node_ids": list(match.evidence_node_ids),
        }
        if match.kind == "channel":
            channel = self.graph.channels[match.item_id]
            entry.update(
                {
                    "label": channel.label,
                    "summary": channel.summary,
                    "status": channel.status,
                    "relation_origin": channel.relation_origin,
                }
            )
        else:
            entry["snippet"] = match.text[:320]
        return entry

    def _evidence_entry(self, node_id: str) -> dict[str, Any] | None:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return None
        return {
            "node_id": node.node_id,
            "node_type": node.node_type,
            "graph_date": node.graph_date,
            "source_id": node.source_id,
            "root_id": node.root_id,
            "ref_keys": sorted(node.ref.keys()),
            "snippet": node_search_text(node, max_chars=900)[:700],
        }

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
                "node_types": sorted(request.node_types) if request.node_types else None,
                "expand_hops": request.expand_hops,
                "max_neighbors": request.max_neighbors,
                "relation_types": sorted(request.relation_types) if request.relation_types else None,
            },
            "matches": [],
            "evidence": [],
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
        # Keep room for graph paths and continuation handles after evidence snippets.
        reserve = min(4_000, max_chars // 4)

        omitted_matches = 0
        for match in result.matches:
            entry = self._match_entry(match)
            payload["matches"].append(entry)
            if not self._fits(payload, max_chars, reserve):
                payload["matches"].pop()
                omitted_matches += 1

        evidence_ids: list[str] = []
        for match in result.matches:
            for node_id in match.evidence_node_ids:
                if node_id not in evidence_ids:
                    evidence_ids.append(node_id)

        omitted_evidence: list[str] = []
        for node_id in evidence_ids:
            entry = self._evidence_entry(node_id)
            if entry is None:
                continue
            payload["evidence"].append(entry)
            if not self._fits(payload, max_chars, reserve):
                payload["evidence"].pop()
                omitted_evidence.append(node_id)

        omitted_paths = 0
        for path in result.expansion_paths:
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
            if not self._fits(payload, max_chars, min(600, max_chars // 10)):
                payload["expansion_paths"].pop()
                omitted_paths += 1

        for match in result.matches:
            if match.kind != "channel":
                continue
            channel = self.graph.channels[match.item_id]
            if channel.status and channel.status not in {"active", "confirmed"}:
                uncertainty = {
                    "item_id": channel.node_id,
                    "status": channel.status,
                    "reason": "Channel is an inferred retrieval structure and must be verified against G1 evidence.",
                }
                payload["uncertainties"].append(uncertainty)
                if not self._fits(payload, max_chars, min(600, max_chars // 10)):
                    payload["uncertainties"].pop()

        continuation = payload["continuation"]
        continuation["omitted_match_count"] = omitted_matches
        continuation["omitted_evidence_count"] = len(omitted_evidence)
        continuation["omitted_path_count"] = omitted_paths
        payload["truncated"] = bool(omitted_matches or omitted_evidence or omitted_paths)

        for node_id in omitted_evidence[:20]:
            continuation["read_evidence"].append({"node_id": node_id, "offset": 0})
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
            elif payload["evidence"]:
                removed = payload["evidence"].pop()
                continuation["omitted_evidence_count"] += 1
                continuation["read_evidence"] = [{"node_id": removed["node_id"], "offset": 0}]
            elif payload["matches"]:
                payload["matches"].pop()
                continuation["omitted_match_count"] += 1
            else:
                payload["continuation"] = {
                    "omitted_match_count": len(result.matches),
                    "omitted_evidence_count": len(evidence_ids),
                    "omitted_path_count": len(result.expansion_paths),
                    "read_evidence": [],
                }
                break

        return ContextPackage(payload)
