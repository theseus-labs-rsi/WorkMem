"""Independent CLI: python -m graph_context_mem.node_summary --help."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import sys

from graph_context_mem.providers.generation import GenerationConfig, OpenAICompatibleTextGenerator
from graph_context_mem.common.loader import GraphPaths, load_graph
from graph_context_mem.build.node.models import NodeSummaryConfig, safe_path
from graph_context_mem.build.node.pipeline import build_node_index


def create_generator(workers):
    config = replace(GenerationConfig.from_env('node_summary'), max_concurrency=workers)
    return OpenAICompatibleTextGenerator(config)


def parser():
    result = argparse.ArgumentParser(description="Build independent topic summaries from complete original graph nodes")
    result.add_argument("--root", type=Path, required=True)
    result.add_argument("--run-id", required=True)
    result.add_argument("--start-date", required=True)
    result.add_argument("--end-date", required=True)
    result.add_argument("--output-dir", type=Path, required=True)
    result.add_argument("--workers", type=int, default=24)
    result.add_argument('--construction-language', choices=('zh', 'en'), default='zh')
    result.add_argument("--summary-max-chars", type=int, default=1000)
    result.add_argument("--top-summary-max-chars", type=int, default=1000)
    return result


def main(argv=None, *, generator=None):
    args = parser().parse_args(argv)
    owned = generator is None
    try:
        config = NodeSummaryConfig(summary_max_chars=args.summary_max_chars,
            top_summary_max_chars=args.top_summary_max_chars, workers=args.workers,
            construction_language=args.construction_language)
        start, end = date.fromisoformat(args.start_date), date.fromisoformat(args.end_date)
        if start > end:
            raise ValueError("start date must not exceed end date")
        paths = GraphPaths.resolve(args.root, args.run_id)
        output = safe_path(args.output_dir)
        for source in (paths.g1_dir.resolve(), paths.g2_output_dir.resolve()):
            if output == source or output in source.parents or source in output.parents:
                raise ValueError("output overlaps source artifact directory")
        graph = load_graph(paths)
        dated, undated = [], 0
        for node in graph.nodes.values():
            if not node.graph_date:
                undated += 1
                continue
            try:
                value = date.fromisoformat(node.graph_date)
            except (ValueError, TypeError):
                raise ValueError("source contains an invalid graph_date") from None
            dated.append((value, node))
        selected = [node for value, node in dated if start <= value <= end]
        if not selected:
            raise ValueError("requested date range contains no available dated nodes")
        if generator is None:
            generator = create_generator(config.workers)
        report = build_node_index(selected, generator=generator, config=config, output_dir=output,
            source_identity={"root": str(args.root.resolve()), "run_id": paths.run_id,
                             "start_date": start.isoformat(), "end_date": end.isoformat()},
            report_context={"selection": {"start_date": start.isoformat(), "end_date": end.isoformat(),
                "available_start": min(value for value, _ in dated).isoformat(),
                "available_end": max(value for value, _ in dated).isoformat(), "undated_excluded": undated}})
        print(json.dumps(report, ensure_ascii=False))
        return 1 if report["failed"] else 0
    except (ValueError, OSError) as error:
        # Provider/source exceptions may contain private paths or data. Keep stderr
        # metadata-only; node request failures are recorded in private diagnostics.
        print(json.dumps({"status": "error", "error_type": type(error).__name__}), file=sys.stderr)
        return 2
    finally:
        if owned and generator is not None:
            generator.client.close()




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.node_summary')
del _preserve_public_identity

if __name__ == "__main__":
    raise SystemExit(main())
