"""Calendar workspace prepare → one existing summary runner → atomic day files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from graph_context_mem.build.workspace import (atomic_json, atomic_text, checked_path, digest, load_workspace,
    prepare_workspace, read_object, read_rows, rows_text, workspace_lock)
from graph_context_mem.common.models import GraphNode
from graph_context_mem.build.node.models import NodeSummaryConfig
from graph_context_mem.observability.progress import call_step,current_run,current_stage


def sync_vectors_after_stage(args,stage):
    from graph_context_mem.retrieval.vector.store import sync_vectors_after_stage as sync
    return sync(args,stage)


def build_node_index(*args, **kwargs):
    # Keep prepare/import independent of generation and all its provider imports.
    from graph_context_mem.build.node.pipeline import build_node_index as build
    return build(*args, **kwargs)


def create_generator(workers):
    from graph_context_mem.build.node.cli import create_generator as create
    return create(workers)


def summarize_workspace(workspace, *, generator=None, config=NodeSummaryConfig()):
    """Summary input is daily workspace rows, never an original graph source."""
    owned = generator is None
    with workspace_lock(workspace) as root:
        manifest, daily, _ = load_workspace(root)
        from graph_context_mem.build.language import check_workspace_language
        check_workspace_language(manifest, config.construction_language)
        rows = [row for values in daily.values() for row in values]
        manifest = {**manifest, "status": "summarizing"}
        if "failure" in manifest:
            manifest["failure_history"] = [*manifest.get("failure_history", []), manifest.pop("failure")]
        atomic_json(root / "manifest.json", manifest)
        try:
            if rows:
                nodes = [GraphNode(row["node_id"], row.get("node_type", "unknown"), row.get("graph_date"),
                    row.get("source_id"), row.get("root_id"), row.get("ref") or {}, row.get("collab_info") or {}, row)
                    for row in rows]
                if generator is None:
                    generator = create_generator(config.workers)
                report = build_node_index(nodes, generator=generator, config=config,
                    output_dir=root / ".pipeline/node-summary",
                    source_identity={"workspace": str(root), "identity": digest({key: manifest[key]
                        for key in ("format", "timezone", "requested_start", "requested_end", "source", "weeks", "days", "counts")})})
            else:
                report = {"status": "complete", "total": 0, "succeeded": 0, "failed": 0, "reused": 0,
                          "generation_calls": 0, "workers": config.workers, "errors": []}
            if report["status"] == "complete":
                results = {row["node_id"]: row for row in read_rows(root / ".pipeline/node-summary/nodes.jsonl", "nodes")} if rows else {}
                published = {}
                for relative, original_rows in daily.items():
                    from graph_context_mem.common.content_status import DERIVED_SUMMARY_FIELDS
                    enriched = [{**{k:v for k,v in row.items() if k not in DERIVED_SUMMARY_FIELDS},
                        **{k:v for k,v in results[row['node_id']].items() if k in DERIVED_SUMMARY_FIELDS}}
                        for row in original_rows]
                    path = root / relative / "nodes.jsonl"
                    text = rows_text(enriched)
                    if path.read_text(encoding="utf-8") != text:
                        atomic_text(path, text)
                    published[relative] = digest(enriched)
                manifest["published_node_hashes"] = published
            manifest.update(status=report["status"], summary_report=report)
            manifest.pop("failure", None)
            atomic_json(root / "manifest.json", manifest)
            return report
        except Exception as error:
            manifest.update(status="failed", failure={"phase": "summarize", "error_type": type(error).__name__, "error": str(error)})
            atomic_json(root / "manifest.json", manifest)
            raise
        finally:
            if owned and generator is not None:
                generator.client.close()


def _commands(subparsers):
    for command in ("prepare", "summarize", "build", "replay-days", "replay-weeks", "replay-months", "merge-months", "index-vectors"):
        parser = subparsers.add_parser(command, help={"prepare": "Snapshot and organize source records by calendar day",
            "summarize": "Summarize an existing workspace", "build": "Prepare, summarize, replay days, then weeks",
            "replay-days": "Replay complete enriched workspace days without node summarization",
            "replay-weeks": "Replay calendar weeks using completed node and daily outputs",
            "replay-months": "Replay months then merge serially using current daily and weekly outputs",
            "merge-months": "Merge current monthly outputs serially",
            "index-vectors":"Backfill persistent vectors without generation or Replay"}[command])
        parser.set_defaults(workspace_command=command)
        parser.add_argument("--workspace", type=Path, required=True)
        parser.add_argument('--construction-language', choices=('zh', 'en'), default='zh',
                            help='Language of generated summaries and Memory; source text is unchanged')
        parser.add_argument('--progress',choices=('auto','bar','plain','off'),default='auto')
        parser.add_argument('--log-dir',type=Path,default=None)
        parser.add_argument('--log-interval',type=float,default=10)
        if command!='prepare':
            parser.add_argument('--enable-vectors',action='store_true')
            parser.add_argument('--vector-index',type=Path,default=None)
            parser.add_argument('--vector-dataset',default=None)
            parser.add_argument('--vector-final-store',type=Path,default=None)
            parser.add_argument('--chunk-chars',type=int,default=3000)
            parser.add_argument('--overlap-chars',type=int,default=0)
            parser.add_argument('--embedding-batch-size',type=int,default=32)
        if command=='index-vectors':
            parser.add_argument('--vector-stage',choices=('node','day','week','month','merge','final'),default='final')
            parser.add_argument('--dry-run',action='store_true')
        if command in {"prepare", "build"}:
            parser.add_argument("--nodes-file", type=Path)
            parser.add_argument("--edges-file", type=Path)
            parser.add_argument("--root", type=Path)
            parser.add_argument("--run-id")
            parser.add_argument("--start-date")
            parser.add_argument("--end-date")
        if command in {"summarize", "build"}:
            parser.add_argument("--workers", type=int, default=24)
            parser.add_argument("--summary-max-chars", type=int, default=1000)
            parser.add_argument("--top-summary-max-chars", type=int, default=1000)
        if command in {"build", "replay-days"}:
            parser.add_argument("--replay-workers", type=int, default=24)
        if command in {"build", "replay-weeks"}:
            parser.add_argument("--weekly-workers", type=int, default=8)
            parser.add_argument("--weekly-timeout-seconds", type=int, default=1800)
            parser.add_argument("--weekly-max-corrections", type=int, default=5)
            parser.add_argument("--weekly-max-regenerations", type=int, default=3)
        if command in {"build", "replay-months"}:
            parser.add_argument("--monthly-workers", type=int, default=2)
            parser.add_argument("--monthly-step-days", type=int, default=14)
            parser.add_argument("--monthly-timeout-seconds", type=int, default=1800)
            parser.add_argument("--monthly-max-corrections", type=int, default=5)
            parser.add_argument("--monthly-max-regenerations", type=int, default=3)
            parser.add_argument("--monthly-seed-candidates", type=Path,
                                help="Explicit JSON map of selected month IDs to retained candidate paths")
            parser.add_argument("--monthly-window-limit", type=int,
                                help="Pilot only the first N month windows; skip final merge")
        if command in {"build", "replay-months", "merge-months"}:
            parser.add_argument("--evolution-timeout-seconds", type=int, default=1800)
            parser.add_argument('--merge-mode', choices=('incremental_pairs', 'incremental_single', 'legacy'), default='incremental_single')


def register_workspace_parser(subparsers):
    parser = subparsers.add_parser("workspace", help="Prepare and summarize calendar workspaces")
    _commands(parser.add_subparsers(dest="workspace_command", required=True))


def _prepare_args(args):
    explicit = args.nodes_file is not None or args.edges_file is not None
    paired = args.root is not None or args.run_id is not None
    if explicit == paired:
        raise ValueError("choose explicit nodes/edges or paired root/run")
    if (args.start_date is None) != (args.end_date is None):
        raise ValueError("start-date and end-date must be supplied together")
    attachments = None
    identity = None
    if explicit:
        if args.nodes_file is None or args.edges_file is None:
            raise ValueError("nodes-file and edges-file must be supplied together")
        nodes, edges = args.nodes_file, args.edges_file
    else:
        if args.root is None or not args.run_id or Path(args.run_id).name != args.run_id or args.run_id in {".", ".."}:
            raise ValueError("root and a safe run-id must be supplied together")
        from graph_context_mem.common.loader import GraphPaths
        root = checked_path(args.root)
        # Validate source components before GraphPaths discovery follows directories.
        checked_path(root / "g1_views" / args.run_id)
        checked_path(root / "g2_runs" / args.run_id / "output")
        paths = GraphPaths.resolve(root, args.run_id)
        nodes, edges = paths.g1_dir / "nodes.jsonl", paths.g1_dir / "edges.jsonl"
        attachments = {"g1/metadata.json": paths.g1_dir / "metadata.json"}
        attachments.update({"g2/" + path.name: path for path in sorted(paths.g2_output_dir.iterdir()) if path.is_file()})
        identity = {"root": str(root), "run_id": paths.run_id}
        output = checked_path(args.workspace)
        for source in (paths.g1_dir, paths.g2_output_dir):
            if output == source or output in source.parents or source in output.parents:
                raise ValueError("workspace overlaps source artifact directory")
    return prepare_workspace(nodes, edges, args.workspace, start_date=args.start_date, end_date=args.end_date,
                             source_identity=identity, source_attachments=attachments,
                             construction_language=getattr(args, 'construction_language', 'zh'))


def _run_workspace_args(args, *, generator=None, replay_generator=None, weekly_agent=None,
                       monthly_agent=None, evolution_agent=None):
    try:
        command = args.workspace_command
        from graph_context_mem.build.language import validate_language, check_workspace_language
        language = validate_language(getattr(args, 'construction_language', 'zh'))
        # Fail before invalidating stages or creating progress artifacts.
        if (Path(args.workspace) / 'manifest.json').exists():
            with workspace_lock(args.workspace) as root:
                manifest, _, _ = load_workspace(root)
                check_workspace_language(manifest, language)
        if command=='index-vectors':
            result=call_step('vectors',sync_vectors_after_stage,args,args.vector_stage)
            if current_run():result={**result,'build_logs':str(current_run().log_dir)}
            print(json.dumps(result,ensure_ascii=False))
            return 1 if result['status']=='failed' else 0
        vector_reports={}
        def index_stage(stage):
            if not getattr(args,'enable_vectors',False):return
            try:vector_reports[stage]=call_step(stage+'_vectors',sync_vectors_after_stage,args,stage)
            except Exception as error:
                vector_reports[stage]={'status':'failed','error_type':type(error).__name__,
                    'reason':'Vector synchronization failed; successful Replay artifacts are unchanged'}
        config = NodeSummaryConfig(summary_max_chars=getattr(args, "summary_max_chars", 1000),
            top_summary_max_chars=getattr(args, "top_summary_max_chars", 1000), workers=getattr(args, "workers", 24),
            construction_language=language)
        if command in {'build', 'summarize', 'replay-days', 'replay-weeks'}:
            from graph_context_mem.build.month.workspace import invalidate_monthly_replay
            invalidate_monthly_replay(args.workspace, f'upstream stage requested by workspace {command}')
        if command in {"prepare", "build"}:
            report = call_step('prepare',_prepare_args,args)
        if command in {'build', 'replay-days'}:
            from graph_context_mem.build.week.workspace import invalidate_weekly_replay
            invalidate_weekly_replay(args.workspace, f'upstream stage requested by workspace {command}')
        if command in {"summarize", "build"}:
            # A completed workspace is already an authenticated enriched input.
            # Rebuilding must not even construct a node-summary provider.
            with workspace_lock(args.workspace) as root:
                existing, _, _ = load_workspace(root)
            if existing['status'] != 'complete':
                from graph_context_mem.build.week.workspace import invalidate_weekly_replay
                invalidate_weekly_replay(args.workspace, 'node summaries are being rebuilt')
            if existing['status']=='complete':
                def reuse():
                    cached=existing['summary_report'];progress=current_stage()
                    if progress:
                        progress.configure(total=cached['total'],workers=0,model='未调用（复用已有 Summary）',unit='节点')
                        progress.set_counts(cached['total'],reused=cached['total'])
                    return cached
                report=call_step('node',reuse)
            else:
                report=call_step('node',summarize_workspace,args.workspace,generator=generator,config=config)
            if report['status']=='complete':index_stage('node')
        if command == 'replay-days' or command == 'build' and report['status'] == 'complete':
            from graph_context_mem.build.day.runner import DailyReplayConfig
            from graph_context_mem.build.day.workspace import replay_workspace
            replay = call_step('day',replay_workspace,args.workspace, generator=replay_generator,
                                      config=DailyReplayConfig(workers=args.replay_workers, construction_language=language))
            report = {**report, 'status': replay['status'], 'daily_replay': replay} if command == 'build' else replay
            if replay['status']=='complete':index_stage('day')
        if command == 'replay-weeks' or command == 'build' and report['status'] == 'complete':
            from graph_context_mem.build.week.runner import WeeklyReplayConfig
            from graph_context_mem.build.week.workspace import replay_workspace_weeks
            weekly = call_step('week',replay_workspace_weeks,args.workspace, agent=weekly_agent,
                config=WeeklyReplayConfig(workers=args.weekly_workers,
                    construction_language=language,
                    timeout_seconds=args.weekly_timeout_seconds,
                    max_corrections=args.weekly_max_corrections,
                    max_regenerations=args.weekly_max_regenerations))
            report = {**report, 'status': weekly['status'], 'weekly_replay': weekly} if command == 'build' else weekly
            if weekly['status']=='complete':index_stage('week')
        if command == 'replay-months' or command == 'build' and report['status'] == 'complete':
            from graph_context_mem.build.month.runner import MonthlyReplayConfig
            from graph_context_mem.build.month.workspace import replay_workspace_months
            monthly = call_step('month',replay_workspace_months,args.workspace, agent=monthly_agent,
                window_limit=getattr(args, 'monthly_window_limit', None),
                seed_candidates=read_object(args.monthly_seed_candidates) if getattr(args, 'monthly_seed_candidates', None) else None,
                config=MonthlyReplayConfig(workers=args.monthly_workers, step_days=args.monthly_step_days,
                    construction_language=language,
                    timeout_seconds=args.monthly_timeout_seconds,
                    max_corrections=getattr(args, 'monthly_max_corrections', 5),
                    max_regenerations=getattr(args, 'monthly_max_regenerations', 3)))
            report = {**(report if command == 'build' else {}), 'status': monthly['status'], 'monthly_replay': monthly}
            if monthly['status'] in {'complete','waiting'}:index_stage('month')
        if command == 'merge-months' or (command in {'build', 'replay-months'}
                and getattr(args, 'monthly_window_limit', None) is None
                and report['status'] in {'complete', 'waiting'}):
            from graph_context_mem.build.merge.workspace import merge_workspace_months
            final = call_step('merge',merge_workspace_months,args.workspace, agent=evolution_agent,
                timeout_seconds=args.evolution_timeout_seconds, merge_mode=args.merge_mode,
                construction_language=language)
            report = {**(report if command != 'merge-months' else {}), 'status': final['status'], 'project_evolution': final}
            if final['status'] in {'complete','waiting'}:index_stage('final')
        if vector_reports:report={**report,'vector_indexes':vector_reports}
        if current_run():report={**report,'build_logs':str(current_run().log_dir)}
        print(json.dumps(report, ensure_ascii=False))
        return 1 if report["status"] in {'failed', 'blocked', 'conflict'} or any(v['status']=='failed' for v in vector_reports.values()) else 0
    except (ValueError, OSError, UnicodeError) as error:
        print(json.dumps({"status": "error", "error_type": type(error).__name__}), file=sys.stderr)
        return 2


def run_workspace_args(args,**providers):
    from graph_context_mem.observability.progress import BuildRun,plan
    try:
        from graph_context_mem.build.language import check_workspace_language
        if (Path(args.workspace) / 'manifest.json').exists():
            with workspace_lock(args.workspace) as root:
                existing, _, _ = load_workspace(root)
                check_workspace_language(existing, getattr(args, 'construction_language', 'zh'))
        interval=getattr(args,'log_interval',10)
        if interval<0:raise ValueError('log-interval must be nonnegative')
        with BuildRun(args.workspace,plan(args.workspace_command,getattr(args,'monthly_window_limit',None)),
            mode=getattr(args,'progress','auto'),log_dir=getattr(args,'log_dir',None),heartbeat_seconds=interval) as run:
            code=_run_workspace_args(args,**providers)
            if code:run.command_failed=True;run.emit('command_failed',exit_code=code)
            return code
    except (ValueError,OSError) as error:
        print(json.dumps({'status':'error','error_type':type(error).__name__}),file=sys.stderr)
        return 2


def main(argv=None, *, generator=None, replay_generator=None, weekly_agent=None,
         monthly_agent=None, evolution_agent=None):
    parser = argparse.ArgumentParser(description="Prepare and summarize Monday–Sunday calendar workspaces")
    _commands(parser.add_subparsers(dest="workspace_command", required=True))
    return run_workspace_args(parser.parse_args(argv), generator=generator, replay_generator=replay_generator,
                              weekly_agent=weekly_agent, monthly_agent=monthly_agent, evolution_agent=evolution_agent)




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.workspace_pipeline')
del _preserve_public_identity

if __name__ == "__main__":
    raise SystemExit(main())
