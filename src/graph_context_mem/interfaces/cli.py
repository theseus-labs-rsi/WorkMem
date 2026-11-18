"""Operator CLI for validation, indexing, retrieval, and MCP startup."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Sequence

from graph_context_mem.common.config import GraphContextSettings
from graph_context_mem.providers.embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingProvider
from graph_context_mem.legacy.index import GraphIndex, graph_fingerprint
from graph_context_mem.common.loader import load_graph


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _provider(settings: GraphContextSettings, override: EmbeddingProvider | None) -> EmbeddingProvider:
    return override or OpenAICompatibleEmbeddingProvider(settings.embedding)


def _doctor(settings: GraphContextSettings) -> int:
    from graph_context_mem.interfaces.mcp_server import GraphContextService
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
    _, derived_index = GraphContextService.load_derived(settings, graph)
    payload['derived_status'] = 'ready' if derived_index is not None else 'not_built'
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
    from graph_context_mem.interfaces.mcp_server import GraphContextService
    if not settings.index_path.is_file():
        raise FileNotFoundError(f"Index not found: {settings.index_path}; run `graph-context index` first")
    service = GraphContextService.from_settings(settings, embedding_provider=provider)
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
        reference_time=args.reference_time,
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
    search_parser.add_argument('--reference-time')

    query = subparsers.add_parser('query', help='Query unified layered workspace memory')
    query.add_argument('query')
    query.add_argument('--reference-time')
    query.add_argument('--start-date')
    query.add_argument('--end-date')
    query.add_argument('--top-k', type=int, default=12)
    query.add_argument('--max-chars', type=int, default=8_000)
    query.add_argument('--memory-kinds', help='Comma-separated Memory kinds')
    query.add_argument('--task-context', type=json.loads,
        help='JSON object of actual task entities/project_ids/task_types/stage/deliverable_type/audience')

    subparsers.add_parser("serve", help="Run the stdio MCP Server")
    ingest = subparsers.add_parser('ingest-agent-run', help='Snapshot a completed Agent turn without model initialization')
    for name in ('data-source-id', 'session-id', 'turn-id', 'workspace', 'feedback-root'):
        ingest.add_argument('--'+name, required=True)
    ingest.add_argument('--question', default='')
    ingest.add_argument('--answer', default='')
    ingest.add_argument('--completed-at')
    ingest.add_argument('--trace-dir')
    ingest.add_argument('--metadata', help='JSON turn metadata containing question and answer')
    from graph_context_mem.build.pipeline import register_workspace_parser
    register_workspace_parser(subparsers)
    construct=subparsers.add_parser('construct',help='Build derived Replay and Memory artifacts')
    construct.add_argument('--start-date',required=True)
    construct.add_argument('--end-date',required=True)
    construct.add_argument('--force',action='store_true')
    construct.add_argument('--workers',type=int,default=int(os.environ.get('GRAPH_CONTEXT_CONSTRUCTION_WORKERS','8')))
    subparsers.add_parser('status',help='Show construction progress and current build')
    daily = subparsers.add_parser('daily-replay', help='Build independent natural-day Replay from enriched JSONL nodes')
    for name in ('nodes-file', 'start-date', 'end-date', 'output-dir'):
        daily.add_argument('--' + name, required=True)
    daily.add_argument('--workers', type=int, default=24)
    daily.add_argument('--construction-language', choices=('zh', 'en'), default='zh')
    return parser


def _daily_replay(args, runner=None):
    from graph_context_mem.build.day.runner import DailyReplayConfig, DailyReplayRunner, read_daily_nodes
    nodes = read_daily_nodes(args.nodes_file)
    config = DailyReplayConfig(workers=args.workers, construction_language=args.construction_language)
    if runner is None:
        from graph_context_mem.providers.generation import GenerationConfig
        from graph_context_mem.build.day.agent import ClaudeCodeDailyReplayAgent
        runner = DailyReplayRunner(ClaudeCodeDailyReplayAgent(GenerationConfig.from_env('daily_replay'),
            construction_language=args.construction_language), config)
    outcomes = runner.run(nodes, args.start_date, args.end_date, args.output_dir)
    failed = any(day['status'] == 'failed' for day in outcomes.values())
    _emit({'status': 'failed' if failed else 'completed', 'days': outcomes})
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None, *, embedding_provider: EmbeddingProvider | None = None, construction_pipeline=None, daily_replay_runner=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == 'daily-replay':
        return _daily_replay(args, daily_replay_runner)
    if args.command == 'ingest-agent-run':
        from graph_context_mem.legacy.feedback import ingest_agent_run
        metadata = json.loads(Path(args.metadata).read_text()) if args.metadata else {}
        event = ingest_agent_run(data_source_id=args.data_source_id, session_id=args.session_id,
            turn_id=args.turn_id, question=metadata.get('question', args.question), answer=metadata.get('answer', args.answer),
            workspace=args.workspace, feedback_root=args.feedback_root, completed_at=metadata.get('completed_at', args.completed_at),
            trace_dir=args.trace_dir, task_metadata=metadata.get('task_metadata', {}))
        _emit({'status': 'ingested', 'event_id': event.event_id}); return 0
    if args.command == 'workspace':
        from graph_context_mem.build.pipeline import run_workspace_args
        return run_workspace_args(args)
    if args.command=='status':
        from graph_context_mem.legacy.artifact_store import DerivedArtifactStore
        from graph_context_mem.common.loader import GraphPaths, DEFAULT_SECONDARY_ROOT
        from graph_context_mem.legacy.construction import ConstructionPipeline
        root=Path(os.environ.get('GRAPH_CONTEXT_DERIVED_ROOT',str(Path.cwd()/'indexes'/'derived')))
        run_id=os.environ.get('GRAPH_CONTEXT_RUN_ID')
        if not run_id: run_id=GraphPaths.resolve(Path(os.environ.get('GRAPH_CONTEXT_ROOT',str(DEFAULT_SECONDARY_ROOT)))).run_id
        # Reading status never initializes generation, embeddings, or a raw index.
        obj=object.__new__(ConstructionPipeline); obj.store=DerivedArtifactStore(root,run_id)
        _emit(obj.status()); return 0
    if args.command=='construct' and construction_pipeline is not None:
        from dataclasses import asdict
        _emit(asdict(construction_pipeline.run(args.start_date,args.end_date,force=args.force))); return 0
    if args.command == "serve":
        from graph_context_mem.interfaces.mcp_server import main as serve

        serve()
        return 0
    settings = GraphContextSettings.from_env()
    if args.command == "doctor":
        return _doctor(settings)
    provider = _provider(settings, embedding_provider)
    if args.command=='construct':
        from dataclasses import asdict
        from graph_context_mem.legacy.artifact_store import DerivedArtifactStore
        from graph_context_mem.legacy.construction import ConstructionPipeline
        from graph_context_mem.providers.generation import GenerationConfig, OpenAICompatibleTextGenerator
        from graph_context_mem.legacy.windowing import WindowPlanner
        from graph_context_mem.legacy.replay_builder import ReplayBuilder
        from graph_context_mem.legacy.evolution_builder import EvolutionBuilder
        from graph_context_mem.legacy.memory.fact_builder import FactMemoryBuilder
        from graph_context_mem.legacy.memory.procedure_builder import ProcedureMemoryBuilder
        from graph_context_mem.legacy.memory.preference_builder import PreferenceMemoryBuilder
        from graph_context_mem.legacy.memory.experience_builder import ExperienceMemoryBuilder
        from graph_context_mem.legacy.memory.reconciler import MemoryReconciler
        generator=OpenAICompatibleTextGenerator(GenerationConfig.from_env())
        pipeline=ConstructionPipeline(graph=load_graph(settings.paths),graph_fingerprint=graph_fingerprint(settings.paths),
            store=DerivedArtifactStore(settings.derived_root or Path.cwd()/'derived',settings.paths.run_id),planner=WindowPlanner(),
            replay_builder=ReplayBuilder(generator),evolution_builder=EvolutionBuilder(generator),
            memory_builders=tuple(c(generator) for c in (FactMemoryBuilder,ProcedureMemoryBuilder,PreferenceMemoryBuilder,ExperienceMemoryBuilder)),
            reconciler=MemoryReconciler(provider,generator),embedding_provider=provider,workers=args.workers,
            feedback_root=settings.feedback_root,data_source_id=settings.data_source_id)
        _emit(asdict(pipeline.run(args.start_date,args.end_date,force=args.force))); return 0
    if args.command == "index":
        return _index(settings, provider, force=args.force)
    if args.command == "search":
        return _search(settings, provider, args)
    if args.command == 'query':
        from graph_context_mem.interfaces.mcp_server import GraphContextService
        service = GraphContextService.from_settings(settings, embedding_provider=provider)
        _emit(service.query_workspace(query=args.query, reference_time=args.reference_time,
            start_date=args.start_date, end_date=args.end_date, top_k=args.top_k,
            max_chars=args.max_chars, memory_kinds=_split_csv(args.memory_kinds), task_context=args.task_context))
        return 0
    raise AssertionError(f"Unhandled command: {args.command}")




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.cli')
del _preserve_public_identity

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"graph-context: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
