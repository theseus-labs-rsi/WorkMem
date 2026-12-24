"""Resumable orchestration of existing construction and readonly Agent APIs."""
from graph_context_mem.common.runtime import required, resolve_agent_path
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback
import uuid

from . import ADAPTER_VERSION, PROTOCOL
from graph_context_mem.benchmarks.longmemeval_s_star.artifacts import encode, file_sha, lock, read, rows, safe, sha, verify_prepared, write

CORE = Path(__file__).resolve().parents[4]
QUERY_TEMPLATE = ('The history chats are between you and a user. Based on the relevant chat history, '
    'answer the question as concisely as you can, using a single phrase if possible.\n\n {question} \n\n Answer:')


def run_path(layout, run_id):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}', run_id):
        raise ValueError('run ID must be a simple directory name')
    return safe(layout.runs/run_id)


def code_signature(agent_path):
    paths = sorted((CORE/'src/graph_context_mem').rglob('*.py'))
    entries = [(str(p.relative_to(CORE)), file_sha(p)) for p in paths]
    entries.append(('ClaudeCode.js', file_sha(Path(agent_path).expanduser().resolve(strict=True))))
    return sha(encode(entries))


from .snapshot import snapshot_signature


def _config(env, agent_path):
    from graph_context_mem.providers.generation import generation_model
    env = os.environ if env is None else env
    return {'adapter':ADAPTER_VERSION, 'protocol':PROTOCOL, 'code_signature':code_signature(agent_path),
        'stage_models': {stage: generation_model(stage, env=env) for stage in
            ('node_summary', 'daily_replay', 'weekly_replay', 'monthly_replay', 'monthly_merge')},
        'model':generation_model('query', env=env),
        'openai_base_url':required('WORKMEM_OPENAI_BASE_URL', env),
        'anthropic_base_url':required('WORKMEM_ANTHROPIC_BASE_URL', env),
        'max_input_chars':int(env.get('WORKMEM_GENERATION_MAX_INPUT_CHARS','262144')),
        'max_output_tokens':int(env.get('WORKMEM_GENERATION_MAX_OUTPUT_TOKENS','16384')),
        'generation_rpm':int(env.get('WORKMEM_GENERATION_RPM','50000')),
        'generation_tpm':int(env.get('WORKMEM_GENERATION_TPM','10000000')),
        'generation_concurrency':int(env.get('WORKMEM_GENERATION_CONCURRENCY','32')),
        'sdk_max_output_tokens_env':env.get('CLAUDE_CODE_MAX_OUTPUT_TOKENS'),
        'daily_agent_path':str(Path(env.get('GRAPH_CONTEXT_DAILY_AGENT_PATH') or agent_path).expanduser().resolve()),
        'daily_node':env.get('GRAPH_CONTEXT_DAILY_NODE','node'),
        'daily_timeout_seconds':float(env.get('GRAPH_CONTEXT_DAILY_TIMEOUT_SECONDS','1800')),
        'daily_max_retries':int(env.get('GRAPH_CONTEXT_DAILY_MAX_RETRIES','3'))}


def _group(manifest, group_id):
    match = [g for g in manifest['groups'] if g['group_id'] == group_id]
    if len(match) != 1: raise ValueError('unknown group')
    return match[0]


def _last_report(path):
    import json
    result = None
    for line in path.read_text(encoding='utf8').splitlines():
        try: item = json.loads(line)
        except ValueError: continue
        if isinstance(item, dict) and 'status' in item: result = item
    return result


def _redact_log(path, env):
    key = env.get('WORKMEM_API_KEY','')
    if key and path.exists():
        value = path.read_bytes()
        if key.encode() in value: write(path, value.replace(key.encode(), b'[REDACTED]'))


def build_group(layout, run_id, group_id, *, workers=24, replay_workers=24,
        weekly_workers=8, monthly_workers=2, timeout_seconds=1800,
        agent_path=None, env=None, process=None, construction_language='zh'):
    from graph_context_mem.build.language import validate_language
    validate_language(construction_language)
    if construction_language == 'en' and not layout.index_version:
        raise ValueError('English construction requires an explicit new --index-version')
    manifest = verify_prepared(layout); group = _group(manifest, group_id)
    environment = dict(os.environ if env is None else env)
    agent_path = resolve_agent_path(agent_path, environment)
    environment['GRAPH_CONTEXT_AGENT_PATH'] = str(agent_path)
    config = _config(environment, agent_path)
    source = layout.group(group_id); workspace = layout.workspace(group_id)
    settings = dict(workers=workers, replay_workers=replay_workers, weekly_workers=weekly_workers,
        monthly_workers=monthly_workers, timeout_seconds=timeout_seconds,
        construction_language=construction_language)
    identity = dict(config=config, settings=settings, revision=layout.revision,
        group_id=group_id,index_version=layout.index_version,source_sha256=file_sha(source/'nodes.jsonl'))
    signature = sha(encode(identity)); run = run_path(layout, run_id)
    receipt_path = workspace/'.benchmark-build.json'
    control = workspace.parent/'.build-control'/group_id
    if process is None and config['daily_agent_path'] != str(Path(agent_path).resolve()):
        raise ValueError('Use the shared agent for all benchmark stages')
    # A stable lock/binding outside the evidence workspace covers ALL run IDs.
    # Never re-attest old enriched nodes under a changed model/configuration.
    with lock(control), lock(run/'builds'/group_id):
        binding = control/'binding.json'
        if binding.exists() and read(binding).get('signature') != signature:
            raise ValueError('workspace build binding/configuration changed; retain it and choose a new workspace version')
        if not binding.exists() and workspace.exists() and any(workspace.iterdir()):
            raise ValueError('unbound existing workspace; refusing to adopt unknown summaries')
        write(binding,dict(signature=signature,identity=identity),immutable=True)
        if receipt_path.exists():
            old = read(receipt_path)
            if old.get('signature') == signature and old.get('status') == 'complete':
                if snapshot_signature(workspace) != old['snapshot_signature']:
                    raise ValueError('completed build snapshot changed; inspect rather than silently reuse')
                write(run/'builds'/group_id/'receipt.json', old)
                return old
        attempt = run/'builds'/group_id/('attempt-'+uuid.uuid4().hex[:12])
        attempt.mkdir(parents=True, mode=0o700)
        command = [sys.executable,'-m','graph_context_mem.workspace_pipeline','build',
            '--nodes-file',str(source/'nodes.jsonl'),'--edges-file',str(source/'edges.jsonl'),
            '--workspace',str(workspace),'--workers',str(workers),'--replay-workers',str(replay_workers),
            '--weekly-workers',str(weekly_workers),'--monthly-workers',str(monthly_workers),
            '--weekly-timeout-seconds',str(timeout_seconds),'--monthly-timeout-seconds',str(timeout_seconds),
            '--evolution-timeout-seconds',str(timeout_seconds),
            '--construction-language',construction_language]
        record = dict(identity, signature=signature, status='running', command=command,
            workspace=str(workspace), attempt_dir=str(attempt), started_at=datetime.now(timezone.utc).isoformat())
        write(attempt/'receipt.json', record); write(run/'builds'/group_id/'receipt.json', record)
        environment['PYTHONDONTWRITEBYTECODE']='1'; environment['PYTHONPATH']=str(CORE/'src')
        started = time.monotonic()
        try:
            with (attempt/'stdout.log').open('w') as stdout, (attempt/'stderr.log').open('w') as stderr:
                os.chmod(stdout.name,0o600); os.chmod(stderr.name,0o600)
                completed = (process or subprocess.run)(command, cwd=CORE, env=environment,
                    stdout=stdout, stderr=stderr, check=False)
            report = _last_report(attempt/'stdout.log')
            if completed.returncode != 0 or not report or report.get('status') != 'complete':
                raise RuntimeError('construction did not complete; inspect build report and checkpoints')
            record.update(status='complete', report=report, snapshot_signature=snapshot_signature(workspace))
            if code_signature(agent_path) != config['code_signature']:
                raise RuntimeError('construction code changed during build; receipt not reusable')
        except Exception as error:
            record.update(status='failed', error_type=type(error).__name__, error=str(error))
            write(attempt/'failure.txt', traceback.format_exc().encode())
        finally:
            for name in ('stdout.log','stderr.log','failure.txt'): _redact_log(attempt/name, environment)
            record['elapsed_seconds']=round(time.monotonic()-started,6)
            write(attempt/'receipt.json', record); write(run/'builds'/group_id/'receipt.json', record)
        if record['status'] == 'complete': write(receipt_path, record)
        return record


def verify_build(layout, group_id, config):
    workspace = layout.workspace(group_id)
    record = read(workspace/'.benchmark-build.json')
    if record.get('status') != 'complete' or record.get('config') != config:
        raise ValueError('completed build/config does not match this Agent run')
    if record['source_sha256'] != file_sha(layout.group(group_id)/'nodes.jsonl'):
        raise ValueError('build source changed')
    if record['snapshot_signature'] != snapshot_signature(workspace):
        raise ValueError('build snapshot hash mismatch')
    return record


def select_questions(tasks, *, pilot=False):
    if not pilot: return tasks
    selected = []; kinds = set()
    for row in tasks:
        if row['question_type'] not in kinds:
            selected.append(row); kinds.add(row['question_type'])
    abstention = next((r for r in tasks if r.get('abstention')), None)
    if abstention and abstention not in selected: selected.append(abstention)
    return selected


def predict(layout, run_id, *, group_id='group-001', pilot=False, query_workers=1,
        timeout_seconds=1800, enable_embedding=False, agent_path=None, env=None, query_runner=None):
    manifest = verify_prepared(layout); _group(manifest,group_id)
    environment = dict(os.environ if env is None else env)
    agent_path = resolve_agent_path(agent_path, environment)
    environment['GRAPH_CONTEXT_AGENT_PATH'] = str(agent_path)
    config = _config(environment, agent_path)
    build = verify_build(layout,group_id,config)
    tasks = [r for r in rows(layout.evaluation) if r['group_id'] == group_id]
    selected = select_questions(tasks,pilot=pilot)
    if query_workers < 1 or query_workers > 24: raise ValueError('query_workers must be in [1,24]')
    run = run_path(layout,run_id)
    if query_runner is None:
        from graph_context_mem.agent.runner import run_workspace_query
        query_runner = run_workspace_query
    with lock(run):
        write(run/'config.json', dict(config, revision=layout.revision,
            index_version=layout.index_version,query_template=QUERY_TEMPLATE, tool_policy='replay_mcp_only'),immutable=True)
        write(run/'builds'/group_id/'receipt.json',build)
        def one(task):
            qid=task['question_id']; ident=sha(qid.encode())[:24]
            path=run/'queries'/group_id/ident/'prediction.json'
            identity=dict(config=config,build_signature=build['snapshot_signature'],question_id=qid,
                group_id=group_id,question=task['question'],template=QUERY_TEMPLATE,
                timeout_seconds=timeout_seconds,enable_embedding=enable_embedding)
            if enable_embedding:
                identity['embedding_config'] = {
                    'WORKMEM_OPENAI_BASE_URL': config['openai_base_url'],
                    'WORKMEM_EMBEDDING_MODEL': environment.get('WORKMEM_EMBEDDING_MODEL'),
                    'WORKMEM_EMBEDDING_MAX_INPUT_CHARS': environment.get('WORKMEM_EMBEDDING_MAX_INPUT_CHARS'),
                }
            signature=sha(encode(identity))
            if path.exists():
                previous=read(path)
                if previous['signature'] != signature: raise ValueError('prediction checkpoint signature mismatch')
                if previous['status'] == 'completed':
                    if file_sha(Path(previous['agent_run_dir'])/'answer.md') != previous['answer_sha256']:
                        raise ValueError('completed answer artifact changed')
                    return previous
            attempt=path.parent/('attempt-'+uuid.uuid4().hex[:12]); attempt.mkdir(parents=True,mode=0o700)
            result=dict(group_id=group_id,question_id=qid,question_index=task['question_index'],
                signature=signature,status='running',attempt_dir=str(attempt))
            write(path,result)
            try:
                answer=query_runner(layout.workspace(group_id),QUERY_TEMPLATE.format(question=task['question']),
                    dataset='memoryagentbench_longmemeval_s_star_'+group_id, output_root=attempt,
                    timeout_seconds=timeout_seconds,agent_path=agent_path,env=environment,
                    enable_embedding=enable_embedding,min_original_nodes=1,tool_policy='replay_mcp_only')
                result.update(status=answer['status'],agent_run_dir=answer['run_dir'],
                    usage=answer.get('usage'),elapsed_seconds=answer.get('elapsed_seconds'),
                    snapshot_id=answer.get('snapshot_id'),error=answer.get('error'))
                if answer['status'] == 'completed':
                    if not isinstance(answer.get('answer'),str) or not answer['answer'].strip():
                        raise ValueError('completed Agent returned no answer')
                    result.update(output=answer['answer'],answer_sha256=file_sha(Path(answer['run_dir'])/'answer.md'))
                if snapshot_signature(layout.workspace(group_id)) != build['snapshot_signature']:
                    raise ValueError('Agent changed the shared build snapshot')
            except Exception as error:
                result.update(status='failed',error_type=type(error).__name__,error=str(error))
                write(attempt/'failure.txt',traceback.format_exc().encode()); _redact_log(attempt/'failure.txt',environment)
            key=environment.get('WORKMEM_API_KEY','')
            if key and isinstance(result.get('error'),str):result['error']=result['error'].replace(key,'[REDACTED]')
            write(attempt/'prediction.json',result); write(path,result)
            return result
        with ThreadPoolExecutor(max_workers=query_workers) as executor:
            futures=[executor.submit(one,t) for t in selected]
            for future in as_completed(futures): future.result()
        all_predictions=[read(p) for p in sorted((run/'queries').glob('group-*/*/prediction.json'))]
        write(run/'predictions.jsonl',b''.join(encode(p) for p in all_predictions))
        report=dict(expected=manifest['counts']['questions'],selected=len(selected),
            completed=sum(p['status']=='completed' for p in all_predictions),
            failed=sum(p['status']!='completed' for p in all_predictions),
            attempted=len(all_predictions),group_id=group_id,pilot=pilot)
        # Selected scope and whole-benchmark coverage are both explicit.
        report['expected']=len(tasks) if len(manifest['groups']) == 1 else manifest['counts']['questions']
        write(run/'prediction-summary.json',report)
        return report
