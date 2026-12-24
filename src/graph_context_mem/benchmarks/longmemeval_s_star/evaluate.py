"""ID-aligned official prompt bridge with explicit pending/error coverage."""
from graph_context_mem.common.runtime import required
import ast
import os
from pathlib import Path
import time

from graph_context_mem.benchmarks.longmemeval_s_star.artifacts import encode, file_sha, lock, read, rows, safe, sha, verify_prepared, write
from graph_context_mem.benchmarks.longmemeval_s_star.runner import run_path


def align(references, predictions):
    keys={(r['group_id'],r['question_id']) for r in references}
    if len(keys) != len(references): raise ValueError('duplicate reference ID')
    lookup={}
    for p in predictions:
        key=p['group_id'],p['question_id']
        if key in lookup: raise ValueError('duplicate prediction ID')
        if key not in keys: raise ValueError('unknown prediction ID/group')
        lookup[key]=p
    return [(r,lookup.get((r['group_id'],r['question_id']))) for r in references]


def load_prompt_function(path):
    path=safe(path); tree=ast.parse(path.read_text(encoding='utf8'))
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='get_anscheck_prompt']
    if len(nodes) != 1: raise ValueError('upstream judge prompt function not found')
    # Trusted, pinned upstream source: execute only this pure function, no imports/main/download.
    namespace={}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),'exec'),namespace)
    return namespace['get_anscheck_prompt'],file_sha(path)


def summarize(references, scores, predictions):
    aligned=align(references,scores); pred=align(references,predictions)
    completed={(r['group_id'],r['question_id']) for r,p in pred if p and p.get('status')=='completed'}
    if any(s and s.get('status')=='scored' and (r['group_id'],r['question_id']) not in completed for r,s in aligned):
        raise ValueError('stale score has no current completed prediction')
    def stats(items):
        graded=[s for r,s in items if s and s.get('status')=='scored']
        correct=sum(s['correct'] is True for s in graded)
        total=len(items)
        return dict(expected=total,scored=len(graded),correct=correct,pending=total-len(graded),
            accuracy_complete=(correct/total if total and len(graded)==total else None),
            accuracy_scored_only=correct/len(graded) if graded else None)
    report=stats(aligned)
    report['by_type']={k:stats([(r,s) for r,s in aligned if r['question_type']==k])
        for k in sorted({r['question_type'] for r in references})}
    report['abstention']=stats([(r,s) for r,s in aligned if r['abstention']])
    report['prediction_completed']=sum(bool(p and p.get('status')=='completed') for r,p in pred)
    report['prediction_failed']=sum(bool(p and p.get('status')!='completed') for r,p in pred)
    report['not_attempted']=sum(p is None for r,p in pred)
    report['judge_errors']=sum(bool(s and s.get('status')=='judge_error') for r,s in aligned)
    return report


def evaluate(layout, run_id, *, judge_model=None, judge_base_url=None, env=None, client=None):
    verify_prepared(layout)
    environment=dict(os.environ if env is None else env); run=run_path(layout,run_id)
    refs=rows(layout.evaluation); predictions=rows(run/'predictions.jsonl')
    aligned=align(refs,predictions)
    prompt_fn,prompt_sha=load_prompt_function(layout.base/'MemoryAgentBench/llm_based_eval/longmem_qa_evaluate.py')
    judge_model = (judge_model or environment.get('LONGMEMEVAL_JUDGE_MODEL', '').strip()
                   or required('WORKMEM_MODEL', environment))
    judge_endpoint = judge_base_url or environment.get('LONGMEMEVAL_JUDGE_BASE_URL', '').strip()
    base = judge_endpoint or required('WORKMEM_OPENAI_BASE_URL', environment)
    # Never send a shared credential to a separately configured judge.
    key = environment.get('LONGMEMEVAL_JUDGE_API_KEY', '').strip()
    if not key and not judge_endpoint:
        key = environment.get('WORKMEM_API_KEY', '').strip()
    cap=int(environment.get('WORKMEM_GENERATION_MAX_INPUT_CHARS','262144'))
    if cap<=0: raise ValueError('max_input_chars must be positive')
    judge=dict(model=judge_model,base_url=base,prompt_source_sha256=prompt_sha,max_input_chars=cap,
        temperature=0,max_tokens=10,variant='configured_judge')
    with lock(run/'evaluation'):
        write(run/'evaluation/config.json',judge,immutable=True)
        for ref,prediction in aligned:
            if not prediction or prediction.get('status')!='completed': continue
            prompt=prompt_fn(ref['question_type'],ref['question'],ref['answer'],prediction['output'],
                abstention=ref['abstention'])
            signature=sha(encode(dict(judge=judge,prompt=prompt)))
            path=run/'evaluation/scores'/ref['group_id']/(sha(ref['question_id'].encode())[:24]+'.json')
            if path.exists():
                old=read(path)
                if old.get('signature')!=signature: raise ValueError('judge checkpoint signature mismatch; use a new run')
                if old.get('status')=='scored': continue
            record=dict(group_id=ref['group_id'],question_id=ref['question_id'],signature=signature,
                status='pending',judge=judge,prompt=prompt)
            if key or client is not None:
                started=time.monotonic()
                try:
                    from graph_context_mem.providers.generation import check_input_chars
                    check_input_chars('',prompt,cap)
                    import httpx
                    active=client or httpx.Client(timeout=120)
                    try:
                        response=active.post(base.rstrip('/')+'/chat/completions',headers={'Authorization':'Bearer '+key},
                            json=dict(model=judge_model,messages=[dict(role='user',content=prompt)],
                                temperature=0,max_tokens=10,n=1))
                        response.raise_for_status(); body=response.json()
                    finally:
                        if client is None: active.close()
                    text=body['choices'][0]['message']['content'].strip()
                    if not text: raise ValueError('empty judge response')
                    # Match upstream's decision rule exactly, not a new rubric/parser.
                    record.update(status='scored',correct='yes' in text.lower(),response=text,usage=body.get('usage'))
                except Exception as error:
                    record.update(status='judge_error',error_type=type(error).__name__,
                        error=str(error).replace(key,'[REDACTED]') if key else str(error))
                record['elapsed_seconds']=round(time.monotonic()-started,6)
            write(path,record)
        scores=[read(p) for p in sorted((run/'evaluation/scores').glob('group-*/*.json'))]
        summary=summarize(refs,scores,predictions); summary['judge']=judge
        write(run/'evaluation/scores.jsonl',b''.join(encode(s) for s in scores))
        write(run/'evaluation/summary.json',summary)
        return summary
