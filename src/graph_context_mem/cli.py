"""Operator CLI for validation, indexing, retrieval, and MCP startup."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Sequence

from .config import GraphContextSettings
from .embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingProvider
from .index import GraphIndex, graph_fingerprint
from .loader import load_graph
from .mcp_server import GraphContextService


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _provider(settings: GraphContextSettings, override: EmbeddingProvider | None) -> EmbeddingProvider:
    return override or OpenAICompatibleEmbeddingProvider(settings.embedding)


def _doctor(settings: GraphContextSettings) -> int:
    graph = load_graph(settings.paths)
    payload = {
        "status": "ready",
        "root": str(settings.paths.root),
        "run_id": settings.paths.run_id,
        "g1_dir": str(settings.paths.g1_dir),
        "g2_output_dir": str(settings.paths.g2_output_dir),
        "g1_node_count": len(graph.nodes),
        "g1_edge_count": len(graph.edges),
        "channel_count": len(graph.channels),
        "channel_membership_count": len(graph.channel_memberships),
        "index_path": str(settings.index_path),
        "index_exists": settings.index_path.is_file(),
        "embedding_base_url": settings.embedding.base_url,
        "embedding_model": settings.embedding.model,
        "api_key_configured": bool(os.environ.get("ARK_API_KEY")),
    }
    if settings.index_path.is_file():
        index = GraphIndex.load(settings.index_path)
        payload["index_run_id"] = index.run_id
        payload["index_record_count"] = len(index.records)
    _emit(payload)
    return 0


def _index(
    settings: GraphContextSettings,
    provider: EmbeddingProvider,
    *,
    force: bool,
) -> int:
    fingerprint = graph_fingerprint(settings.paths)
    if settings.index_path.is_file() and not force:
        existing = GraphIndex.load(settings.index_path)
        if existing.run_id == settings.paths.run_id and existing.fingerprint == fingerprint:
            _emit(
                {
                    "status": "ready",
                    "reused": True,
                    "run_id": existing.run_id,
                    "record_count": len(existing.records),
                    "index_path": str(settings.index_path),
                    "fingerprint": existing.fingerprint,
                }
            )
            return 0
    graph = load_graph(settings.paths)
    index = GraphIndex.build(
        graph,
        settings.index_path,
        provider,
        fingerprint=fingerprint,
    )
    _emit(
        {
            "status": "ready",
            "reused": False,
            "run_id": index.run_id,
            "record_count": len(index.records),
            "index_path": str(settings.index_path),
            "fingerprint": index.fingerprint,
        }
    )
    return 0


def _split_csv(value: str | None) -> list[str] | None:
    if not value:
        return None
    values = [item.strip() for item in value.split(",") if item.strip()]
    return values or None


def _search(settings: GraphContextSettings, provider: EmbeddingProvider, args: argparse.Namespace) -> int:
    if not settings.index_path.is_file():
        raise FileNotFoundError(f"Index not found: {settings.index_path}; run `graph-context index` first")
    graph = load_graph(settings.paths)
    index = GraphIndex.load(settings.index_path)
    service = GraphContextService(graph=graph, index=index, embedding_provider=provider)
    payload = service.search_context(
        query=args.query,
        top_k=args.top_k,
        start_date=args.start_date,
        end_date=args.end_date,
        node_types=_split_csv(args.node_types),
        expand_hops=args.expand_hops,
        max_neighbors=args.max_neighbors,
        relation_types=_split_csv(args.relation_types),
        max_chars=args.max_chars,
    )
    _emit(payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="graph-context")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor", help="Validate graph, index, and model configuration")

    index_parser = subparsers.add_parser("index", help="Build or reuse the persistent hybrid index")
    index_parser.add_argument("--force", action="store_true")

    search_parser = subparsers.add_parser("search", help="Run hybrid retrieval without MCP")
    search_parser.add_argument("query")
    search_parser.add_argument("--top-k", type=int, default=8)
    search_parser.add_argument("--start-date")
    search_parser.add_argument("--end-date")
    search_parser.add_argument("--node-types", help="Comma-separated G1 node types")
    search_parser.add_argument("--expand-hops", type=int, choices=(0, 1, 2), default=1)
    search_parser.add_argument("--max-neighbors", type=int, default=8)
    search_parser.add_argument("--relation-types", help="Comma-separated relation types")
    search_parser.add_argument("--max-chars", type=int, default=6_000)

    subparsers.add_parser("serve", help="Run the stdio MCP Server")
    return parser


def main(argv: Sequence[str] | None = None, *, embedding_provider: EmbeddingProvider | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        from .mcp_server import main as serve

        serve()
        return 0
    settings = GraphContextSettings.from_env()
    if args.command == "doctor":
        return _doctor(settings)
    provider = _provider(settings, embedding_provider)
    if args.command == "index":
        return _index(settings, provider, force=args.force)
    if args.command == "search":
        return _search(settings, provider, args)
    raise AssertionError(f"Unhandled command: {args.command}")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"graph-context: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
