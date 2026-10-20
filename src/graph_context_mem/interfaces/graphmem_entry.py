"""Small build/query/run adapter; construction remains owned by workspace_pipeline."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys


def _query_parser(command):
    parser=argparse.ArgumentParser(prog=f'graphmem.sh {command}',
        description='Run ClaudeCode against a selected Replay workspace. run also accepts workspace build options.')
    parser.add_argument('--workspace',type=Path,required=True)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--query')
    group.add_argument('--query-file',type=Path)
    parser.add_argument('--dataset')
    parser.add_argument('--output-root',type=Path)
    parser.add_argument('--timeout-seconds',type=int,default=1800,help='Agent timeout; -1 disables it')
    parser.add_argument('--agent-path',type=Path)
    parser.add_argument('--enable-embedding',action='store_true')
    parser.add_argument('--prompt-language',choices=('en','zh'),default='en',help='Project-added Agent prompt language: en (default) or zh; answer language follows the task')
    parser.add_argument('--min-original-nodes',type=int,default=1,help='Legacy compatibility value (1-50); protocol enforcement is off by default, so this does not reject answers or trigger corrections')
    return parser


def main(argv=None, *, build_runner=None, query_runner=None):
    args=list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {'-h','--help'}:
        print('Usage: graphmem.sh {build|query|run} [options]\n'
              '  build: existing node → day → week → month → final pipeline\n'
              '  query: --workspace PATH --query TEXT (or --query-file PATH)\n'
              '  run:   build options plus --query TEXT; query only after a successful build\n'
              'Use COMMAND --help for its arguments. Credentials: ARK_API_KEY in environment.')
        return 0
    command=args.pop(0)
    if command not in {'build','query','run'}:
        raise SystemExit('Unknown command; use build, query or run')
    if command=='build':
        if build_runner is None:
            from graph_context_mem.build.pipeline import main as build_runner
        return build_runner(['build',*args])
    parser=_query_parser(command)
    if command=='query':
        options=parser.parse_args(args);build_args=None
    else:
        options,remaining=parser.parse_known_args(args)
        build_args=['build','--workspace',str(options.workspace),*remaining]
        from graph_context_mem.build.pipeline import _commands
        validator=argparse.ArgumentParser(prog='graphmem.sh run (build options)')
        _commands(validator.add_subparsers(dest='workspace_command',required=True))
        validator.parse_args(build_args)
    try:
        query=options.query if options.query is not None else options.query_file.read_text(encoding='utf8')
    except (OSError,UnicodeError):
        parser.error('Unable to read query-file as UTF-8')
    if not query.strip():parser.error('query must not be empty')
    if options.timeout_seconds!=-1 and options.timeout_seconds<=0:
        parser.error('timeout-seconds must be positive or -1')
    if not 1<=options.min_original_nodes<=50:parser.error('legacy min-original-nodes value must be in [1,50]')
    build_report=None
    if command=='run':
        if build_runner is None:
            from graph_context_mem.build.pipeline import main as build_runner
        stream=io.StringIO()
        with redirect_stdout(stream):code=build_runner(build_args)
        try:build_report=json.loads(stream.getvalue())
        except ValueError:build_report={'status':'unknown','note':'build did not emit one JSON report'}
        if code:
            print(json.dumps({'status':'build_failed','build':build_report},ensure_ascii=False))
            return code
    if query_runner is None:
        from graph_context_mem.agent.runner import run_workspace_query as query_runner
    kwargs={k:getattr(options,k) for k in ('dataset','output_root','timeout_seconds','enable_embedding','min_original_nodes','prompt_language')}
    if options.agent_path is not None:kwargs['agent_path']=options.agent_path
    try:
        result=query_runner(options.workspace,query,**kwargs)
    except (OSError,ValueError,RuntimeError) as error:
        # Provider bodies/credentials must never reach the public CLI error.
        print(json.dumps({'status':'error','error_type':type(error).__name__,
            'error':'Query preflight failed; check workspace, credentials, runtime and input limit.'},ensure_ascii=False),file=sys.stderr)
        return 2
    if build_report is not None:result={**result,'build':build_report}
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result.get('status')=='completed' else 1




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.graphmem_entry')
del _preserve_public_identity

if __name__=='__main__':
    raise SystemExit(main())
