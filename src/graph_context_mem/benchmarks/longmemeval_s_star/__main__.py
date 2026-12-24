"""python -m graph_context_mem.benchmarks.longmemeval_s_star --help"""
from graph_context_mem.common.runtime import required
import argparse
import json
import sys

from . import HF_REVISION
from graph_context_mem.benchmarks.longmemeval_s_star.artifacts import Layout, verify_prepared


def main(argv=None):
    parser=argparse.ArgumentParser(description='Versioned LongMemEval S-star adapter (full-history protocol)')
    parser.add_argument('--benchmark-root',default=None)
    parser.add_argument('--revision',default=HF_REVISION)
    parser.add_argument('--index-version',help='Explicit new construction variant; existing indexes are never relabelled')
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('prepare',help='Convert the pinned raw snapshot without model calls')
    commands.add_parser('verify',help='Verify prepared file hashes and coverage')
    for name in ('build','predict','evaluate'):
        sub=commands.add_parser(name)
        sub.add_argument('--run-id',required=True)
        if name in {'build','predict'}:
            sub.add_argument('--group',default='group-001')
            sub.add_argument('--timeout-seconds',type=int,default=1800)
        if name=='build':
            sub.add_argument('--construction-language',choices=('zh','en'),default='zh')
            sub.add_argument('--workers',type=int,default=24)
            sub.add_argument('--replay-workers',type=int,default=24)
            sub.add_argument('--weekly-workers',type=int,default=8)
            sub.add_argument('--monthly-workers',type=int,default=2)
        if name=='predict':
            sub.add_argument('--agent-path',default=None)
            sub.add_argument('--pilot',action='store_true')
            sub.add_argument('--query-workers',type=int,default=1)
            sub.add_argument('--enable-embedding',action='store_true')
        if name=='evaluate':
            sub.add_argument('--judge-model',default=None)
            sub.add_argument('--judge-base-url')
    args=parser.parse_args(argv)
    try:
        layout=Layout(args.benchmark_root or required('WORKMEM_BENCHMARK_ROOT'),args.revision,args.index_version)
        if args.command=='prepare':
            from graph_context_mem.benchmarks.longmemeval_s_star.converter import prepare
            result=prepare(layout)
        elif args.command=='verify': result=verify_prepared(layout)
        elif args.command=='build':
            from graph_context_mem.benchmarks.longmemeval_s_star.runner import build_group
            result=build_group(layout,args.run_id,args.group,workers=args.workers,replay_workers=args.replay_workers,
                weekly_workers=args.weekly_workers,monthly_workers=args.monthly_workers,
                timeout_seconds=args.timeout_seconds, construction_language=args.construction_language)
        elif args.command=='predict':
            from graph_context_mem.benchmarks.longmemeval_s_star.runner import predict
            result=predict(layout,args.run_id,group_id=args.group,pilot=args.pilot,query_workers=args.query_workers,
                timeout_seconds=args.timeout_seconds,agent_path=args.agent_path,enable_embedding=args.enable_embedding)
        else:
            from graph_context_mem.benchmarks.longmemeval_s_star.evaluate import evaluate
            result=evaluate(layout,args.run_id,judge_model=args.judge_model,judge_base_url=args.judge_base_url)
        print(json.dumps(result,ensure_ascii=False))
        return int(result.get('status')=='failed' or bool(result.get('failed')) or bool(result.get('judge_errors')))
    except (ValueError,OSError,ImportError) as error:
        # Never echo provider secrets or dataset text on the public console.
        print(json.dumps(dict(status='error',error_type=type(error).__name__,message=str(error)
            if isinstance(error,ValueError) else 'See private logs or dependency setup')),file=sys.stderr)
        return 2


if __name__=='__main__': raise SystemExit(main())
