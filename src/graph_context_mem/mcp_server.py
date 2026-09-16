"""MCP adapter exposing Graph2.0 retrieval to Claude Code and other agents."""

from __future__ import annotations

import json
from typing import Any

from mcp.server import MCPServer

from .config import GraphContextSettings
from .context_package import ContextPackageBuilder
from .embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingProvider
from .index import GraphIndex, node_search_text
from .loader import load_graph
from .models import GraphData
from .retrieval import HybridRetriever, SearchRequest


class GraphContextService:
    def __init__(self, graph: GraphData, index: GraphIndex, embedding_provider: EmbeddingProvider) -> None:
        self.graph = graph
        self.index = index
        self.embedding_provider = embedding_provider
        self.retriever = HybridRetriever(index, graph)
        self.package_builder = ContextPackageBuilder(graph)

    @classmethod
    def from_settings(cls, settings: GraphContextSettings) -> "GraphContextService":
        if not settings.index_path.is_file():
            raise FileNotFoundError(
                f"Index not found at {settings.index_path}; run `graph-context index` before starting MCP"
            )
        graph = load_graph(settings.paths)
        index = GraphIndex.load(settings.index_path)
        provider = OpenAICompatibleEmbeddingProvider(settings.embedding)
        return cls(graph=graph, index=index, embedding_provider=provider)

    def search_context(
        self,
        *,
        query: str,
        top_k: int = 8,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: list[str] | None = None,
        expand_hops: int = 1,
        max_neighbors: int = 8,
        relation_types: list[str] | None = None,
        max_chars: int = 6_000,
    ) -> dict[str, Any]:
        request = SearchRequest(
            query=query,
            top_k=top_k,
            start_date=start_date,
            end_date=end_date,
            node_types=frozenset(node_types) if node_types else None,
            expand_hops=expand_hops,
            max_neighbors=max_neighbors,
            relation_types=frozenset(relation_types) if relation_types else None,
        )
        query_vector = self.embedding_provider.embed([query])[0]
        result = self.retriever.search(request, query_vector)
        return self.package_builder.build(result, request, max_chars=max_chars).to_dict()

    def expand_channel(
        self,
        *,
        channel_id: str,
        max_members: int = 20,
        include_snippets: bool = True,
    ) -> dict[str, Any]:
        if max_members < 1 or max_members > 100:
            raise ValueError("max_members must be between 1 and 100")
        channel = self.graph.channels.get(channel_id)
        if channel is None:
            raise ValueError(f"Unknown channel_id: {channel_id}")
        members: list[dict[str, Any]] = []
        for node_id in channel.member_node_ids[:max_members]:
            node = self.graph.nodes.get(node_id)
            if node is None:
                continue
            entry: dict[str, Any] = {
                "node_id": node.node_id,
                "node_type": node.node_type,
                "graph_date": node.graph_date,
                "source_id": node.source_id,
                "root_id": node.root_id,
                "ref_keys": sorted(node.ref.keys()),
            }
            if include_snippets:
                entry["snippet"] = node_search_text(node, max_chars=800)[:600]
            members.append(entry)
        return {
            "channel_id": channel.node_id,
            "label": channel.label,
            "summary": channel.summary,
            "status": channel.status,
            "relation_origin": channel.relation_origin,
            "member_count": len(channel.member_node_ids),
            "members": members,
            "truncated": len(members) < len(channel.member_node_ids),
        }

    def read_evidence(self, *, node_id: str, offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        if offset < 0:
            raise ValueError("offset must not be negative")
        if max_chars < 1 or max_chars > 50_000:
            raise ValueError("max_chars must be between 1 and 50000")
        node = self.graph.nodes.get(node_id)
        if node is None:
            raise ValueError(f"Unknown node_id: {node_id}")
        raw = json.dumps(node.raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        content = raw[offset : offset + max_chars]
        next_offset = offset + len(content)
        return {
            "node_id": node.node_id,
            "node_type": node.node_type,
            "graph_date": node.graph_date,
            "source_id": node.source_id,
            "root_id": node.root_id,
            "offset": offset,
            "content": content,
            "next_offset": next_offset if next_offset < len(raw) else None,
            "total_chars": len(raw),
        }


def create_server(service: GraphContextService) -> MCPServer:
    server = MCPServer(
        name="graph-context-mem",
        title="GraphContextMem",
        description="Hybrid retrieval and evidence expansion over Graph2.0 artifacts.",
    )

    @server.tool(
        description="Search Channels and G1 evidence, then optionally expand explicit graph neighbors.",
        structured_output=True,
    )
    def search_context(
        query: str,
        top_k: int = 8,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: list[str] | None = None,
        expand_hops: int = 1,
        max_neighbors: int = 8,
        relation_types: list[str] | None = None,
        max_chars: int = 6_000,
    ) -> dict[str, Any]:
        return service.search_context(
            query=query,
            top_k=top_k,
            start_date=start_date,
            end_date=end_date,
            node_types=node_types,
            expand_hops=expand_hops,
            max_neighbors=max_neighbors,
            relation_types=relation_types,
            max_chars=max_chars,
        )

    @server.tool(
        description="Expand a G2 Channel into its grounding G1 members.",
        structured_output=True,
    )
    def expand_channel(
        channel_id: str,
        max_members: int = 20,
        include_snippets: bool = True,
    ) -> dict[str, Any]:
        return service.expand_channel(
            channel_id=channel_id,
            max_members=max_members,
            include_snippets=include_snippets,
        )

    @server.tool(
        description="Read a raw G1 evidence node with character-based pagination.",
        structured_output=True,
    )
    def read_evidence(node_id: str, offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        return service.read_evidence(node_id=node_id, offset=offset, max_chars=max_chars)

    return server


def main() -> None:
    settings = GraphContextSettings.from_env()
    create_server(GraphContextService.from_settings(settings)).run("stdio")


if __name__ == "__main__":
    main()

