"""Private, source-bound exhausted Memory isolation and public coverage accounting.

This policy never validates or repairs a model row. Only the terminal generated
failure path can authorize a new receipt; retained transcripts authorize reuse.
"""
from copy import deepcopy
from dataclasses import asdict
from datetime import date
import json
import os
from pathlib import Path
import stat

from graph_context_mem.legacy.derived_models import Granularity
from graph_context_mem.legacy.evolution_recovery import (_MEMORY_EXHAUSTION, FailureRecorder, INPUT_RESERVE,
    MEMORY_RECOVERY_POLICY, configured_secrets)
from graph_context_mem.providers.generation import check_input_chars, input_char_limit
from graph_context_mem.legacy.prompts import MEMORY_SYSTEMS
from graph_context_mem.legacy.replay_builder import _digest
from graph_context_mem.legacy.memory.base import GeneratedMemoryBuilder, _bounded_prompts, validate_source
from graph_context_mem.legacy.memory.models import MemoryKind

POLICY='strict-memory-extraction-quarantine-v1'
COVERAGE_PATH='memory/extraction_coverage.jsonl'


def is_exhausted_memory_output(error):
    proof=getattr(error,'_memory_exhaustion',None)
    return (isinstance(proof,tuple) and len(proof)==2
        and proof[0] is _MEMORY_EXHAUSTION and len(proof[1])==2)


def _private_path(build, relative, *, directory=False, create=False):
    build=Path(build).absolute()
    if build!=build.resolve() or not build.is_dir():
        raise OSError('Quarantine build path must be an existing real directory')
    path=build
    parts=Path(relative).parts
    if not parts or Path(relative).is_absolute() or '..' in parts:
        raise ValueError('Invalid quarantine path')
    for index,part in enumerate(parts):
        path=path/part
        is_directory=directory or index<len(parts)-1
        if create and is_directory:
            try: path.mkdir(mode=0o700)
            except FileExistsError: pass
        info=path.lstat()
        if (info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=(0o700 if is_directory else 0o600)
                or (not stat.S_ISDIR(info.st_mode) if is_directory else
                    not stat.S_ISREG(info.st_mode) or info.st_nlink!=1)):
            raise OSError('Quarantine artifacts must be privately owned regular paths')
    return path


def _read_private(build,relative):
    path=_private_path(build,relative)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        before=path.lstat(); opened=os.fstat(fd)
        if ((before.st_dev,before.st_ino)!=(opened.st_dev,opened.st_ino)
                or opened.st_uid!=os.getuid() or stat.S_IMODE(opened.st_mode)!=0o600
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink!=1):
            raise OSError('Quarantine path changed')
        with os.fdopen(fd,encoding='utf-8',closefd=False) as handle: return handle.read()
    finally: os.close(fd)


def _records(build):
    return [json.loads(line) for line in _read_private(build,
        'private/memory-validation/evolution-failures.jsonl').splitlines() if line.strip()]


def _check_pair(records,kind):
    if not isinstance(records,list) or len(records)!=2:
        raise ValueError('Quarantine requires both original failure attempts')
    first,second=records
    for attempt,row in enumerate(records,1):
        if (not isinstance(row,dict) or not isinstance(row.get('error'),dict)
                or not isinstance(row.get('source'),dict) or not isinstance(row.get('request'),dict)
                or not isinstance(row['request'].get('system'),str)
                or not isinstance(row['request'].get('envelope'),dict)
                or 'failed_output' not in row
                or row.get('schema')!=2 or row.get('event')!='failure' or row.get('stage')!='memory'
                or row.get('kind')!=str(kind) or row.get('policy')!=MEMORY_RECOVERY_POLICY
                or row.get('attempt')!=attempt or not row.get('correlation_id')
                or row.get('phase') not in {'output_validation','generation'}):
            raise ValueError('Invalid exhausted Memory transcript')
        if row['phase']=='generation' and (row['error'].get('code')!='content_json_decode'
                or row['error'].get('type')!='GenerationParseError'
                or not isinstance(row.get('generation_diagnostic',{}).get('message_content'),str)):
            raise ValueError('Non-generated-content failure cannot be quarantined')
        if row['phase']=='output_validation' and row['error'].get('type')!='GeneratedOutputValidationError':
            raise ValueError('Non-Memory-output validation cannot be quarantined')
    if (first['correlation_id']!=second['correlation_id'] or first['source']!=second['source']
            or first['request'].get('system')!=second['request'].get('system')
            or first['request'].get('envelope')!=first['source']):
        raise ValueError('Quarantine attempts do not belong to one original invocation')
    correction=second['request'].get('envelope',{})
    failed=(first.get('generation_diagnostic',{}).get('message_content')
        if first['phase']=='generation' else first['failed_output'])
    original={k:v for k,v in correction.items() if k not in {'_failed_response','_validation_feedback'}}
    if (original!=first['source'] or correction.get('_failed_response')!=failed
            or not isinstance(correction.get('_validation_feedback'),dict)):
        raise ValueError('Quarantine correction lost original input or failed output')


def _receipt_relative(checkpoint_key,kind):
    return 'private/memory-quarantine/'+_digest([checkpoint_key,str(kind)])+'.json'


def has_quarantine_receipt(build,checkpoint_key,kind):
    path=Path(build)/_receipt_relative(checkpoint_key,kind)
    return path.exists() or path.is_symlink()


def verify_quarantine_receipt(build,checkpoint_key,kind,*,source_input_digest):
    """Single integrity boundary shared by construction and operations observers."""
    MemoryKind(kind)
    receipt=json.loads(_read_private(build,_receipt_relative(checkpoint_key,kind)))
    if (set(receipt)!={'schema','policy','checkpoint_key','kind','source_input_digest',
            'diagnostic_records','payload_sha256'} or receipt['schema']!=1
            or receipt['policy']!=POLICY or receipt['checkpoint_key']!=checkpoint_key
            or receipt['kind']!=str(kind) or receipt['source_input_digest']!=source_input_digest
            or receipt['payload_sha256']!=_digest({k:v for k,v in receipt.items() if k!='payload_sha256'})):
        raise ValueError('Quarantine receipt identity/checksum mismatch')
    _check_pair(receipt['diagnostic_records'],kind)
    retained=_records(build)
    if any(record not in retained for record in receipt['diagnostic_records']):
        raise ValueError('Quarantine transcript is missing or changed')
    return receipt


def _rendered_requests(builder,source,build):
    # Render through the builder's actual bounded-source implementation. This is
    # a read-only equivalence proof; it adds no generator call or prompt field.
    if not isinstance(builder,GeneratedMemoryBuilder):
        return ()
    validate_source(source)
    limit=input_char_limit(builder.generator,builder.max_input_chars)
    system=MEMORY_SYSTEMS[builder.kind]
    redactor=FailureRecorder(Path(build)/'private/memory-validation',
        secrets=configured_secrets(builder.generator),stage='memory',kind=str(builder.kind))
    requests=[]
    for granularity in Granularity:
        if source.source_granularity is not None and granularity!=source.source_granularity: continue
        entries=tuple(e for e in source.replay_entries if e.granularity==granularity
            and (not source.target_window_ids or e.window_id in source.target_window_ids))
        if not entries: continue
        for prompt in _bounded_prompts(builder.kind,source,entries,
                builder.max_input_chars-len(system)-INPUT_RESERVE):
            check_input_chars(system,prompt,limit)
            requests.append(redactor._redact({'system':system,'envelope':json.loads(prompt)}))
    return requests


def _matches_source(records,requests):
    return any(records[0]['request']==request for request in requests)


def _write_receipt(build,checkpoint_key,kind,source_input_digest,records):
    _check_pair(records,kind)
    retained=_records(build)
    if any(row not in retained for row in records):
        raise ValueError('Exhaustion proof was not retained by FailureRecorder')
    receipt={'schema':1,'policy':POLICY,'checkpoint_key':checkpoint_key,'kind':str(kind),
        'source_input_digest':source_input_digest,'diagnostic_records':deepcopy(records)}
    receipt['payload_sha256']=_digest(receipt)
    directory=_private_path(build,'private/memory-quarantine',directory=True,create=True)
    path=directory/Path(_receipt_relative(checkpoint_key,kind)).name
    try: fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:
        existing=verify_quarantine_receipt(build,checkpoint_key,kind,source_input_digest=source_input_digest)
        if existing!=receipt: raise ValueError('Conflicting immutable quarantine receipt')
        return existing
    try:
        with os.fdopen(fd,'w',encoding='utf-8',closefd=False) as handle:
            json.dump(receipt,handle,ensure_ascii=False,sort_keys=True); handle.flush(); os.fsync(fd)
    finally: os.close(fd)
    return verify_quarantine_receipt(build,checkpoint_key,kind,source_input_digest=source_input_digest)


def record_verified_quarantine(error,source,checkpoint_key,builder,*,build):
    if not is_exhausted_memory_output(error): raise error
    records=list(error._memory_exhaustion[1])
    _check_pair(records,builder.kind)
    if not _matches_source(records,_rendered_requests(builder,source,build)):
        raise ValueError('Exhausted output does not match current bounded Memory source')
    return _write_receipt(build,checkpoint_key,builder.kind,_digest(asdict(source)),records)


def reuse_verified_quarantine(build,checkpoint_key,builder,source):
    if not isinstance(builder,GeneratedMemoryBuilder): return False
    digest=_digest(asdict(source)); relative=_receipt_relative(checkpoint_key,builder.kind)
    path=Path(build)/relative
    if path.exists() or path.is_symlink():
        receipt=verify_quarantine_receipt(build,checkpoint_key,builder.kind,source_input_digest=digest)
        if not _matches_source(receipt['diagnostic_records'],_rendered_requests(builder,source,build)):
            raise ValueError('Receipt differs from current bounded Memory source')
        return True
    diagnostics=Path(build)/'private/memory-validation/evolution-failures.jsonl'
    if not diagnostics.exists() and not diagnostics.is_symlink(): return False
    requests=_rendered_requests(builder,source,build)
    records=_records(build); groups={}
    for row in records:
        if (row.get('stage')=='memory' and row.get('kind')==str(builder.kind)
                and row.get('event')=='failure'):
            groups.setdefault(row.get('correlation_id'),[]).append(row)
    for pair in groups.values():
        if len(pair)!=2: continue
        try: _check_pair(pair,builder.kind)
        except (ValueError,KeyError,TypeError): continue
        if _matches_source(pair,requests):
            _write_receipt(build,checkpoint_key,builder.kind,digest,pair)
            return True
    return False


def inherit_verified_quarantine(previous,build,checkpoint_key,builder,source):
    """Carry only an unchanged published parent's proof into its descendant."""
    if not (Path(previous)/'manifest.json').is_file():
        raise ValueError('Quarantine inheritance requires a published parent')
    digest=_digest(asdict(source))
    receipt=verify_quarantine_receipt(previous,checkpoint_key,builder.kind,source_input_digest=digest)
    records=receipt['diagnostic_records']
    if not _matches_source(records,_rendered_requests(builder,source,build)):
        raise ValueError('Published quarantine differs from current bounded Memory source')
    if has_quarantine_receipt(build,checkpoint_key,builder.kind):
        return verify_quarantine_receipt(build,checkpoint_key,builder.kind,source_input_digest=digest)
    root=_private_path(build,'private/memory-validation',directory=True,create=True)
    recorder=FailureRecorder(root,stage='memory',kind=str(builder.kind))
    path=root/'evolution-failures.jsonl'
    retained=_records(build) if path.exists() or path.is_symlink() else []
    for record in records:
        if record not in retained: recorder._append(record)
    return _write_receipt(build,checkpoint_key,builder.kind,digest,records)


def coverage_row(source,checkpoint_key,kind,status,candidate_count):
    return {'checkpoint_key':checkpoint_key,'input_digest':_digest(asdict(source)),
        'kind':str(kind),'available_from':source.reference_time,
        'source_granularity':str(source.source_granularity),'status':status,
        'candidate_count':candidate_count}


def memory_construction_summary(rows,*,cutoff=None):
    if rows is None:
        return {'policy':None,'coverage':'unknown','attempted_jobs':None,
            'succeeded_jobs':None,'quarantined_jobs':None,'by_kind':{}}
    counts=lambda:dict(attempted_jobs=0,succeeded_jobs=0,quarantined_jobs=0)
    summary={'policy':POLICY,'coverage':'complete',**counts(),
        'by_kind':{str(kind):counts() for kind in MemoryKind}}
    for row in rows:
        date.fromisoformat(row['available_from'])
        if cutoff is not None and row['available_from']>cutoff: continue
        kind=str(MemoryKind(row['kind'])); status=row['status']
        if status not in {'succeeded','quarantined'} or type(row['candidate_count']) is not int or row['candidate_count']<0:
            raise ValueError('Invalid Memory extraction coverage')
        if status=='quarantined' and row['candidate_count']!=0:
            raise ValueError('Quarantined extraction cannot publish candidates')
        for counts in (summary,summary['by_kind'][kind]):
            counts['attempted_jobs']+=1; counts[status+'_jobs']+=1
    if summary['quarantined_jobs']: summary['coverage']='partial'
    return summary


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.quarantine')
del _preserve_public_identity
