"""Calendar workspace prepare → one existing summary runner → atomic day files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .graph_workspace import (atomic_json, atomic_text, checked_path, digest, load_workspace,
    prepare_workspace, read_rows, rows_text, workspace_lock)
from .models import GraphNode
from .node_summary_models import NodeSummaryConfig


def build_node_index(*args, **kwargs):
    # Keep prepare/import independent of generation and all its provider imports.
    from .node_summary_pipeline import build_node_index as build
    return build(*args, **kwargs)


def create_generator(workers):
    from .node_summary import create_generator as create
    return create(workers)


def summarize_workspace(workspace, *, generator=None, config=NodeSummaryConfig()):
    """Summary input is daily workspace rows, never an original graph source."""
    owned = generator is None
    with workspace_lock(workspace) as root:
        manifest, daily, _ = load_workspace(root)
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
                    enriched = [{**row, "summary": results[row["node_id"]]["summary"],
                                 "top_summary": results[row["node_id"]]["top_summary"]} for row in original_rows]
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
    for command in ("prepare", "summarize", "build"):
        parser = subparsers.add_parser(command, help={"prepare": "Snapshot and organize source records by calendar day",
            "summarize": "Summarize an existing workspace", "build": "Prepare then summarize a workspace"}[command])
        parser.set_defaults(workspace_command=command)
        parser.add_argument("--workspace", type=Path, required=True)
        if command != "summarize":
            parser.add_argument("--nodes-file", type=Path)
            parser.add_argument("--edges-file", type=Path)
            parser.add_argument("--root", type=Path)
            parser.add_argument("--run-id")
            parser.add_argument("--start-date")
            parser.add_argument("--end-date")
        if command != "prepare":
            parser.add_argument("--workers", type=int, default=24)
            parser.add_argument("--summary-max-chars", type=int, default=1000)
            parser.add_argument("--top-summary-max-chars", type=int, default=1000)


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
        from .loader import GraphPaths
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
                             source_identity=identity, source_attachments=attachments)


def run_workspace_args(args, *, generator=None):
    try:
        command = args.workspace_command
        config = NodeSummaryConfig(summary_max_chars=getattr(args, "summary_max_chars", 1000),
            top_summary_max_chars=getattr(args, "top_summary_max_chars", 1000), workers=getattr(args, "workers", 24))
        if command in {"prepare", "build"}:
            report = _prepare_args(args)
        if command in {"summarize", "build"}:
            report = summarize_workspace(args.workspace, generator=generator, config=config)
        print(json.dumps(report, ensure_ascii=False))
        return 1 if report["status"] == "failed" else 0
    except (ValueError, OSError, UnicodeError) as error:
        print(json.dumps({"status": "error", "error_type": type(error).__name__}), file=sys.stderr)
        return 2


def main(argv=None, *, generator=None):
    parser = argparse.ArgumentParser(description="Prepare and summarize Monday–Sunday calendar workspaces")
    _commands(parser.add_subparsers(dest="workspace_command", required=True))
    return run_workspace_args(parser.parse_args(argv), generator=generator)


if __name__ == "__main__":
    raise SystemExit(main())
