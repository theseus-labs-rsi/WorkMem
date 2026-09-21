"""MCP adapter exposing Graph2.0 retrieval to Claude Code and other agents."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from mcp.server import MCPServer

from .config import GraphContextSettings
from .context_package import ContextPackageBuilder
from .embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingProvider
from .index import GraphIndex, node_search_text
from .loader import load_graph
from .models import Channel, GraphData, GraphNode
from .retrieval import HybridRetriever, SearchRequest


class TraceWriter:
    def __init__(self, directory: Path | None, turn_id: str | None = None) -> None:
        self.directory = directory
        self.turn_id = turn_id
        self._sequence = 0
        self._lock = Lock()

    def call(self, tool: str, arguments: dict[str, Any], operation: Any) -> dict[str, Any]:
        started_at = datetime.now(UTC).isoformat()
        try:
            output = operation()
        except Exception as error:
            self._write(tool, arguments, None, "failed", started_at, str(error))
            raise
        self._write(tool, arguments, output, "completed", started_at, None)
        return output

    def _write(
        self,
        tool: str,
        arguments: dict[str, Any],
        output: dict[str, Any] | None,
        state: str,
        started_at: str,
        error: str | None,
    ) -> None:
        if self.directory is None:
            return
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        self.directory.mkdir(parents=True, exist_ok=True)
        trace_id = str(uuid4())
        payload = {
            "id": trace_id,
            "turn_id": self.turn_id,
            "sequence": sequence,
            "tool": tool,
            "input": arguments,
            "output": output,
            "state": state,
            "error": error,
            "started_at": started_at,
            "finished_at": datetime.now(UTC).isoformat(),
        }
        destination = self.directory / f"{sequence:04d}-{tool}-{trace_id}.json"
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
        os.replace(temporary, destination)


def _serialize_channel(channel: Channel) -> dict[str, Any]:
    payload = dict(channel.raw)
    payload["channel_id"] = channel.node_id
    payload["member_count"] = len(channel.member_node_ids)
    return payload


def _serialize_node(
    node: GraphNode,
    *,
    include_snippet: bool,
    include_raw: bool = False,
    prefer_raw_text: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_id": node.node_id,
        "node_type": node.node_type,
        "graph_date": node.graph_date,
        "source_id": node.source_id,
        "root_id": node.root_id,
        "ref_keys": sorted(node.ref.keys()),
    }
    if include_snippet:
        raw_text = node.raw.get("text") if prefer_raw_text else None
        snippet_source = (
            raw_text
            if isinstance(raw_text, str) and raw_text.strip()
            else node_search_text(node, max_chars=800)
        )
        payload["snippet"] = snippet_source[:600]
    if include_raw:
        payload["raw"] = node.raw
    return payload


class GraphContextService:
    def __init__(self, graph: GraphData, index: GraphIndex, embedding_provider: EmbeddingProvider) -> None:
        self.graph = graph
        self.index = index
        self.embedding_provider = embedding_provider
        self.retriever = HybridRetriever(index, graph)
        self.package_builder = ContextPackageBuilder(graph)

    @classmethod
    def from_settings(cls, settings: GraphContextSettings) -> GraphContextService:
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

    def list_channels(self) -> dict[str, Any]:
        channels = [
            _serialize_channel(self.graph.channels[channel_id])
            for channel_id in sorted(self.graph.channels)
        ]
        return {
            "run_id": self.graph.run_id,
            "channel_count": len(channels),
            "channels": channels,
        }

    def get_channel_nodes(
        self,
        *,
        channel_id: str,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        channel = self.graph.channels.get(channel_id)
        if channel is None:
            raise ValueError(f"Unknown channel_id: {channel_id}")
        nodes: list[dict[str, Any]] = []
        missing_node_ids: list[str] = []
        for node_id in channel.member_node_ids:
            node = self.graph.nodes.get(node_id)
            if node is None:
                missing_node_ids.append(node_id)
                continue
            nodes.append(
                _serialize_node(
                    node,
                    include_snippet=True,
                    include_raw=include_raw,
                    prefer_raw_text=True,
                )
            )
        return {
            "channel_id": channel.node_id,
            "channel": _serialize_channel(channel),
            "member_count": len(channel.member_node_ids),
            "returned_node_count": len(nodes),
            "missing_member_node_ids": missing_node_ids,
            "nodes": nodes,
        }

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
            members.append(
                _serialize_node(node, include_snippet=include_snippets)
            )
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


def create_server(
    service: GraphContextService,
    *,
    trace_dir: Path | None = None,
    turn_id: str | None = None,
) -> MCPServer:
    trace_writer = TraceWriter(trace_dir, turn_id)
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
        arguments = {
            "query": query,
            "top_k": top_k,
            "start_date": start_date,
            "end_date": end_date,
            "node_types": node_types,
            "expand_hops": expand_hops,
            "max_neighbors": max_neighbors,
            "relation_types": relation_types,
            "max_chars": max_chars,
        }
        return trace_writer.call(
            "search_context",
            arguments,
            lambda: service.search_context(**arguments),
        )

    @server.tool(
        description="List every G2 Channel with its complete source record.",
        structured_output=True,
    )
    def list_channels() -> dict[str, Any]:
        return trace_writer.call(
            "list_channels",
            {},
            service.list_channels,
        )

    @server.tool(
        description=(
            "Return every G1 member node in a Channel; raw node data is opt-in."
        ),
        structured_output=True,
    )
    def get_channel_nodes(
        channel_id: str,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        arguments = {
            "channel_id": channel_id,
            "include_raw": include_raw,
        }
        return trace_writer.call(
            "get_channel_nodes",
            arguments,
            lambda: service.get_channel_nodes(**arguments),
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
        arguments = {
            "channel_id": channel_id,
            "max_members": max_members,
            "include_snippets": include_snippets,
        }
        return trace_writer.call(
            "expand_channel",
            arguments,
            lambda: service.expand_channel(**arguments),
        )

    @server.tool(
        description="Read a raw G1 evidence node with character-based pagination.",
        structured_output=True,
    )
    def read_evidence(node_id: str, offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        arguments = {"node_id": node_id, "offset": offset, "max_chars": max_chars}
        return trace_writer.call(
            "read_evidence",
            arguments,
            lambda: service.read_evidence(**arguments),
        )

    return server


def main() -> None:
    settings = GraphContextSettings.from_env()
    trace_dir_value = os.environ.get("GRAPH_CONTEXT_TRACE_DIR")
    trace_dir = Path(trace_dir_value).resolve() if trace_dir_value else None
    create_server(
        GraphContextService.from_settings(settings),
        trace_dir=trace_dir,
        turn_id=os.environ.get("GRAPH_CONTEXT_TURN_ID"),
    ).run("stdio")


if __name__ == "__main__":
    main()
